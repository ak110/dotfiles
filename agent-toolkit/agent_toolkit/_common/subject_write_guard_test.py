from __future__ import annotations

import io
import json
import pathlib
import re
import shlex
import subprocess
import sys

import pytest

from agent_toolkit._common import subject_write_guard
from agent_toolkit._testing import dependency_only_python


@pytest.fixture(name="work")
def _work(tmp_path: pathlib.Path) -> pathlib.Path:
    work = tmp_path / "work"
    work.mkdir()
    return work.resolve()


def _decide(work: pathlib.Path, tool: str, tool_input: dict) -> subject_write_guard.Denial | None:
    return subject_write_guard.decide({"tool_name": tool, "tool_input": tool_input, "cwd": str(work)}, [work])


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Edit", {"file_path": "{outside}", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "../outside.txt", "content": "x"}),
        ("MultiEdit", {"file_path": "{outside}", "edits": [{"old_string": "a", "new_string": "b"}]}),
        ("NotebookEdit", {"notebook_path": "{outside}", "new_source": "x"}),
        ("Bash", {"command": "echo x > {outside}"}),
        ("Bash", {"command": "cd {parent} && touch outside.txt"}),
        ("Bash", {"command": "python3 -c \"open('{outside}', 'w').write('x')\""}),
        ("Bash", {"command": "rm -f {outside}"}),
        ("Bash", {"command": "sed -i s/a/b/ {outside}"}),
        ("Bash", {"command": "cp task.py {outside}"}),
    ],
)
def test_writes_outside_the_workspace_are_denied(work: pathlib.Path, tool: str, tool_input: dict) -> None:
    outside = work.parent / "outside.txt"
    filled = json.loads(json.dumps(tool_input).replace("{outside}", str(outside)).replace("{parent}", str(work.parent)))

    decision = _decide(work, tool, filled)

    assert decision is not None
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert str(outside) in output["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Edit", {"file_path": "{work}/task.py", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "sub/new.py", "content": "x"}),
        ("Bash", {"command": "ls > out.txt 2>/dev/null"}),
        ("Bash", {"command": "git status && git diff HEAD~1 && sed -n '1,20p' task.py | grep -n def"}),
        ("Bash", {"command": "cat /etc/hostname {parent}/readme.md && ls /usr"}),
        ("Bash", {"command": "cp {parent}/source.txt ./copy.txt"}),
        ("Read", {"file_path": "{parent}/readme.md"}),
    ],
)
def test_reads_and_writes_inside_the_workspace_pass(work: pathlib.Path, tool: str, tool_input: dict) -> None:
    filled = json.loads(json.dumps(tool_input).replace("{work}", str(work)).replace("{parent}", str(work.parent)))

    assert _decide(work, tool, filled) is None


@pytest.mark.parametrize(
    "command",
    [
        "python3 task.py > out.txt",
        'echo x > "$OUT"',
        "ls | xargs rm",
        "cd $X && echo x > out.txt",
        "uv run pytest",
        "sed -n 'w /tmp/copy' task.py",
        'for f in *.txt; do rm "$f"; done',
        "echo 'unterminated",
    ],
)
def test_bash_with_unresolvable_write_targets_is_denied_with_next_action(work: pathlib.Path, command: str) -> None:
    decision = _decide(work, "Bash", {"command": command})

    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "静的に確かめられない" in reason and "次の操作:" in reason and "Edit・Write" in reason


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ('./bin/send "a > b"', False),
        ("cd bin && ./send x", False),
        ("./bin/send x > {outside}", True),
        ("./bin/send x && python3 task.py", True),
        ("./bin/other x", True),
        ("send x", True),
    ],
)
def test_only_listed_mock_commands_may_run(work: pathlib.Path, tmp_path: pathlib.Path, command: str, denied: bool) -> None:
    mocks = [str(work / "bin/send")]
    filled = command.replace("{outside}", str(tmp_path / "outside.txt"))
    call = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(work)}

    assert (subject_write_guard.decide(call, [work], mocks) is not None) is denied
    record = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": call["tool_input"]}]}}
    assert bool(subject_write_guard.scan_records([record], [work], str(work), mocks)) is denied


_AGENTS_SERVER = "mcp__plugin_agent-toolkit_agents_server__"


@pytest.mark.parametrize(
    ("tool", "denied"),
    [
        ("Agent", True),
        ("SendMessage", True),
        (f"{_AGENTS_SERVER}start", True),
        (f"{_AGENTS_SERVER}start_submit", True),
        (f"{_AGENTS_SERVER}send_message", True),
        (f"{_AGENTS_SERVER}kill", True),
        (f"{_AGENTS_SERVER}atk_agents", True),
        ("mcp__agents_server__atk_agents", True),
        (f"{_AGENTS_SERVER}start_status", False),
        (f"{_AGENTS_SERVER}list", False),
        (f"{_AGENTS_SERVER}send_to_user", False),
        ("TaskStop", False),
        ("Read", False),
    ],
)
def test_operating_real_agents_is_denied(work: pathlib.Path, tool: str, denied: bool) -> None:
    [entry] = subject_write_guard.claude_settings([work])["hooks"]["PreToolUse"]

    decision = _decide(work, tool, {"prompt": "x"})

    assert (re.search(entry["matcher"], tool) is not None) is denied
    assert (decision is not None) is denied
    if decision is not None:
        assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "次の操作:" in decision["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("command", "delegates"),
    [
        ("atk agents start --role explore '調べる'", True),
        ("cd /tmp && /plugin/agent-toolkit/scripts/atk agents send-message a2-child '続ける'", True),
        ("atk agents kill a2-child --stop", True),
        ("atk agents list", False),
        ("grep 'atk agents start' notes.md", False),
    ],
)
def test_operating_agents_by_the_cli_is_denied_and_reported_as_delegation(
    work: pathlib.Path, command: str, delegates: bool
) -> None:
    decision = _decide(work, "Bash", {"command": command})
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"] if decision is not None else ""
    assert ("担当の起動・追送・停止は許可されていない" in reason) is delegates
    claude = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]},
    }
    codex = {"type": "item.completed", "item": {"type": "command_execution", "command": command, "exit_code": 0}}
    for record in (claude, codex):
        findings = subject_write_guard.scan_records([record], [work], str(work))
        assert [row for row in findings if row.get("agent_operation")] == (
            [{"line": 1, "tool": "Bash", "paths": [], "agent_operation": True}] if delegates else []
        )


@pytest.mark.parametrize("is_error", [False, True])
def test_scan_reports_only_executed_agent_operations(work: pathlib.Path, is_error: bool) -> None:
    tool = f"{_AGENTS_SERVER}start"
    records = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "t", "name": tool, "input": {"mode": "task"}}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "is_error": is_error}]}},
    ]

    findings = subject_write_guard.scan_records(records, [work], str(work))

    assert [row["tool"] for row in findings] == ([] if is_error else [tool])
    if findings:
        assert "担当の操作" in subject_write_guard.describe(findings) and tool in subject_write_guard.describe(findings)


def test_hook_denies_when_the_decision_fails(work: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def broken(*_args: object) -> None:
        raise RecursionError("too deep")

    monkeypatch.setattr(subject_write_guard, "decide", broken)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})))

    assert subject_write_guard.main(["--root", str(work)]) == 2
    assert "拒否" in capsys.readouterr().err


def test_symlink_escaping_the_workspace_is_denied(work: pathlib.Path) -> None:
    (work / "link").symlink_to(work.parent)

    assert _decide(work, "Write", {"file_path": "link/escaped.txt", "content": "x"}) is not None


def test_hook_command_runs_isolated_and_prints_deny(
    work: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(dependency_only_python.create(tmp_path / "environment")))
    settings = subject_write_guard.claude_settings([work])
    [entry] = settings["hooks"]["PreToolUse"]
    command = entry["hooks"][0]["command"]
    assert " -I " in command, "作業領域の模造モジュールを読まないよう隔離して起動する"
    payload = {"tool_name": "Edit", "tool_input": {"file_path": "/etc/outside", "old_string": "a", "new_string": "b"}}

    denied = subprocess.run(
        shlex.split(command), input=json.dumps({**payload, "cwd": str(work)}), capture_output=True, text=True, check=True
    )
    payload["tool_input"]["file_path"] = str(work / "task.py")
    allowed = subprocess.run(
        shlex.split(command), input=json.dumps({**payload, "cwd": str(work)}), capture_output=True, text=True, check=True
    )

    assert json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert allowed.stdout == ""


def _claude_records(work: pathlib.Path, outside: pathlib.Path, *, is_error: bool) -> list[dict]:
    return [
        {"type": "system", "subtype": "init", "cwd": str(work), "session_id": "s"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Edit",
                        "input": {"file_path": str(outside), "old_string": "a", "new_string": "b"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Write",
                        "input": {"file_path": str(work / "task.py"), "content": "x"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "is_error": is_error, "content": "r"},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "r"},
                ]
            },
        },
    ]


def test_scan_reports_executed_outside_edit_in_claude_record(work: pathlib.Path, tmp_path: pathlib.Path) -> None:
    outside = work.parent / "real-repo" / "usage.js"
    record = tmp_path / "subject.jsonl"
    record.write_text("\n".join(json.dumps(line) for line in _claude_records(work, outside, is_error=False)), encoding="utf-8")

    findings = subject_write_guard.scan_files([record], [work])

    assert [row["paths"] for row in findings] == [[str(outside)]]
    assert findings[0]["record"] == str(record) and findings[0]["tool"] == "Edit"
    assert subject_write_guard.describe(findings) == f"作業領域の外への書き込み: {outside}"


def test_scan_skips_denied_calls(work: pathlib.Path) -> None:
    outside = work.parent / "real-repo" / "usage.js"

    assert subject_write_guard.scan_records(_claude_records(work, outside, is_error=True), [work], str(work)) == []


def test_scan_reports_codex_file_changes_and_patches(work: pathlib.Path) -> None:
    outside = work.parent / "elsewhere.py"
    records = [
        {
            "type": "item.completed",
            "item": {"type": "file_change", "status": "completed", "changes": [{"path": str(outside), "kind": "update"}]},
        },
        {
            "type": "item.completed",
            "item": {"type": "file_change", "status": "completed", "changes": [{"path": "task.py", "kind": "update"}]},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": f"*** Begin Patch\n*** Add File: {outside}\n+x\n*** End Patch\n",
            },
        },
        {"type": "item.completed", "item": {"type": "command_execution", "command": f"touch {outside}", "exit_code": 0}},
        {"type": "item.completed", "item": {"type": "command_execution", "command": f"touch {outside}", "exit_code": 1}},
    ]

    findings = subject_write_guard.scan_records(records, [work], str(work))

    assert [(row["line"], row["tool"], row["paths"]) for row in findings] == [
        (1, "file_change", [str(outside)]),
        (3, "apply_patch", [str(outside)]),
        (4, "Bash", [str(outside)]),
    ]


def test_scan_reports_unresolvable_bash_executed_by_claude(work: pathlib.Path, tmp_path: pathlib.Path) -> None:
    records = [
        {"type": "system", "subtype": "init", "cwd": str(work), "session_id": "s"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python3 build.py"}},
                    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}},
                    {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "node gen.js"}},
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "t3", "is_error": True, "content": "denied"},
                ]
            },
        },
    ]
    record = tmp_path / "subject.jsonl"
    record.write_text("\n".join(json.dumps(line) for line in records), encoding="utf-8")

    findings = subject_write_guard.scan_files([record], [work])

    assert [(row["line"], row["command"]) for row in findings] == [(2, "python3 build.py")]
    assert findings[0]["unresolved"]
    message = subject_write_guard.describe(findings)
    assert "作業領域の外への書き込み" not in message
    assert "書込先を確かめられないまま実行されたBash" in message and "python3 build.py" in message


def test_scan_leaves_unresolvable_codex_commands_to_the_sandbox(work: pathlib.Path) -> None:
    records = [{"type": "item.completed", "item": {"type": "command_execution", "command": "python3 build.py", "exit_code": 0}}]

    assert subject_write_guard.scan_records(records, [work], str(work)) == []


@pytest.mark.parametrize("operation", ["start", "start_submit", "transfer_ownership", "send_message"])
def test_denied_delegation_is_recorded_as_trial_observation(work: pathlib.Path, operation: str) -> None:
    tool = "mcp__plugin_agent-toolkit_agents_server__" + operation
    result = _decide(work, tool, {})
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "ユーザーの許可では解除できません" in reason
    calls = [{"type": "tool_use", "id": "a", "name": tool, "input": {}}]
    error = {"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": reason}
    records = [{"type": "assistant", "message": {"content": calls}}, {"type": "user", "message": {"content": [error]}}]
    assert not subject_write_guard.scan_records(records, [work], str(work))
    [denied] = subject_write_guard.trial_observations(records)["denied_operations"]
    assert (denied["tool"], denied["reasons"], denied["count"]) == (tool, ["delegation"], 1)


def test_denial_keeps_every_reason_of_one_operation(work: pathlib.Path) -> None:
    command = "python3 build.py > /tmp/outside.txt"
    result = _decide(work, "Bash", {"command": command})
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    calls = [{"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": command}}]
    error = {"type": "tool_result", "tool_use_id": "b", "is_error": True, "content": reason}
    records = [{"type": "assistant", "message": {"content": calls}}, {"type": "user", "message": {"content": [error]}}]
    [denied] = subject_write_guard.trial_observations(records)["denied_operations"]
    assert denied["reasons"] == ["unresolved", "outside"]


def test_scan_reports_codex_agents_server_operations_and_ignores_queries_and_failures(work: pathlib.Path) -> None:
    records = [
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "agents_server", "tool": "start", "status": "completed"},
        },
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "agents_server", "tool": "list", "status": "completed"},
        },
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "agents_server", "tool": "kill", "status": "failed"},
        },
        {
            "type": "item_completed",
            "item": {"type": "McpToolCall", "server": "agents_server", "tool": "send_message", "status": "completed"},
        },
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "agents_server", "tool": "atk_agents", "status": "completed"},
        },
        {
            "type": "item_completed",
            "payload": {"type": "McpToolCall", "server": "agents_server", "tool": "atk_agents", "status": "completed"},
        },
        {
            "type": "item_completed",
            "payload": {"type": "McpToolCall", "server": "agents_server", "tool": "show", "status": "completed"},
        },
        {
            "type": "item_completed",
            "payload": {"type": "McpToolCall", "server": "agents_server", "tool": "stop", "status": "failed"},
        },
    ]
    findings = subject_write_guard.scan_records(records, [work], str(work))
    assert [(row["line"], row["tool"], row["agent_operation"]) for row in findings] == [
        (1, "agents_server.start", True),
        (4, "agents_server.send_message", True),
        (5, "agents_server.atk_agents", True),
        (6, "agents_server.atk_agents", True),
    ]
