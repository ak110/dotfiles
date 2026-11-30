"""登録済みhookの出力とイベント別JSON Schemaの整合を検証する。"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
from collections.abc import Callable

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._common.persisted_output_reference import CODEX_NOTICE_REFERENCE_PREFIX
from agent_toolkit._hooks import notice, output_budget
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.hook_output_contract import validate_hook_output

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_HOOK_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "hook.py"
_HOOKS_PATH = _PLUGIN_ROOT / "hooks" / "hooks.json"
# 子プロセスで起動するStopフックへはconftestの待機の差し替えが及ばないため、末尾を`end_turn`で終えるtranscriptを渡し、
# `transcript_scan.wait_for_end_turn`が上限まで待たずに判定へ進むようにする。
_FINISHED_TURN_ENTRIES = [
    {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "完了しました。"}]}}
]

_FIXTURES: dict[tuple[str, str], tuple[str, bool]] = {
    ("PreCompact", "precompact"): ("empty", False),
    ("SessionStart", "rules_context"): ("rules_context_session_start", True),
    ("SubagentStart", "rules_context"): ("rules_context_subagent_start", True),
    ("PreToolUse", "pretooluse"): ("pretooluse", True),
    ("PostToolUse", "posttooluse"): ("posttooluse", True),
    ("PostToolUseFailure", "posttooluse"): ("empty", False),
    ("PermissionDenied", "posttooluse"): ("empty", False),
    ("Stop", "stop"): ("stop", True),
    ("SubagentStop", "subagent_stop_advisor"): ("subagent_stop_advisor", True),
    ("SessionEnd", "session_end_cleanup"): ("empty", False),
    ("StopFailure", "stopfailure_notifier"): ("empty", False),
    ("PermissionRequest", "permissionrequest"): ("permissionrequest", True),
    ("UserPromptSubmit", "user_prompt_submit"): ("user_prompt_submit", True),
}


_CODEX_FIXTURES = {
    (event, "rules_context_codex" if command == "rules_context" else command): spec
    for (event, command), spec in _FIXTURES.items()
    if event not in {"PreCompact", "PostToolUseFailure", "PermissionDenied", "StopFailure", "PermissionRequest"}
}
_CODEX_FIXTURES["Interrupt", "session_activity"] = ("empty", False)


def _registered_hooks(path: pathlib.Path = _HOOKS_PATH) -> set[tuple[str, str]]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    return {
        (event_name, shlex.split(hook["command"].removesuffix(" || exit 1"))[-1])
        for event_name, matcher_groups in manifest["hooks"].items()
        for matcher_group in matcher_groups
        for hook in matcher_group["hooks"]
    }


def _build_fixture(
    event_name: str,
    fixture_name: str,
    tmp_path: pathlib.Path,
) -> tuple[dict[str, object], dict[str, str]]:
    session_id = f"contract-{fixture_name}"
    payload: dict[str, object] = {"hook_event_name": event_name, "session_id": session_id}
    env = os.environ.copy()
    env.update({"TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)})

    if fixture_name == "rules_context_session_start":
        payload["source"] = "startup"
        env.pop("AGENT_TOOLKIT_DELEGATED_SESSION", None)
        env.pop("AGENT_TOOLKIT_OWNER_SESSION", None)
    elif fixture_name == "rules_context_subagent_start":
        payload["agent_id"] = "agent-contract"
        payload["agent_type"] = "general-purpose"
    elif fixture_name == "pretooluse":
        assert session_state.update_state(session_id, lambda _previous: {"plan_mode_skill_invoked": False})
        payload.update(
            {
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__start",
                "tool_input": {"cwd": str(tmp_path)},
            }
        )
    elif fixture_name == "posttooluse":
        payload.update(
            {
                "tool_name": "mcp__plugin_agent-toolkit_agents_server__kill",
                "tool_input": {"session_id": "missing"},
                "tool_response": {},
            }
        )
    elif fixture_name == "stop":
        payload["background_tasks"] = []
        payload["transcript_path"] = str(_write_transcript(tmp_path, _FINISHED_TURN_ENTRIES))
        for name in (
            "AGENT_TOOLKIT_DELEGATED_SESSION",
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION",
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID",
        ):
            env.pop(name, None)
    elif fixture_name == "subagent_stop_advisor":
        payload["last_assistant_message"] = ""
    elif fixture_name == "user_prompt_submit":
        home = tmp_path / "home-prompt"
        plan = home / ".claude" / "plans" / "draft.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# 計画\n", encoding="utf-8")
        assert session_state.update_state(session_id, lambda _previous: {"current_plan_file_path": str(plan)})
        payload["prompt"] = "続行します"
        env.update({"HOME": str(home), "USERPROFILE": str(home)})
    return payload, env


def _assert_context_fits_without_fallback(output: dict) -> None:
    text = notice.output_text(output)
    assert len(text) <= output_budget.HOOK_CONTEXT_CHARS
    assert output_budget.OVER_LIMIT_MARKER not in text
    assert CODEX_NOTICE_REFERENCE_PREFIX not in text


@pytest.mark.parametrize(
    ("host", "event_name", "subcommand"),
    [(host, *key) for host, cases in (("claude-code", _FIXTURES), ("codex", _CODEX_FIXTURES)) for key in sorted(cases)],
)
@pytest.mark.cpu_limit(
    1.5,
    reason=("登録hook子を1回起動しイベントfixtureと公開Schemaを照合する最小起動（Linux限定再確認のCPU合計最大0.520秒）。"),
)
def test_registered_hook_output_matches_event_contract(
    host: str,
    event_name: str,
    subcommand: str,
    tmp_path: pathlib.Path,
) -> None:
    fixtures = _CODEX_FIXTURES if host == "codex" else _FIXTURES
    fixture_name, expects_output = fixtures[event_name, subcommand]
    payload, env = _build_fixture(event_name, fixture_name, tmp_path)
    if host == "codex":
        payload["turn_id"] = "codex-turn"
        if event_name == "PreToolUse":
            payload.update(
                tool_name="Write", tool_input={"file_path": str(tmp_path / "file"), "content": "test " + chr(0xFFFD)}
            )
        elif event_name == "Stop":
            payload["last_assistant_message"] = "完了しました。"
    result = subprocess.run(
        [sys.executable, str(_HOOK_SCRIPT), subcommand],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )

    assert result.returncode == 0
    assert bool(result.stdout.strip()) is expects_output
    if expects_output:
        output = json.loads(result.stdout)
        assert validate_hook_output(event_name, output, host=host) == []
        _assert_context_fits_without_fallback(output)
        if event_name == "UserPromptSubmit" and host == "claude-code":
            assert output["hookSpecificOutput"]["sessionTitle"] == "draft"
            assert not (tmp_path / "claude-agent-toolkit-session-title").exists()


@pytest.mark.parametrize(
    ("event_name", "output"),
    [
        ("PreToolUse", {"hookSpecificOutput": {"additionalContext": "警告"}}),
        (
            "PreToolUse",
            {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "警告"}},
        ),
        ("SessionEnd", {"hookSpecificOutput": {"hookEventName": "SessionEnd"}}),
        (
            "PermissionRequest",
            {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {}}},
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "allow", "message": "不可"},
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "allow", "interrupt": True},
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "deny", "updatedInput": {}},
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "deny", "updatedPermissions": []},
                }
            },
        ),
        (
            "PermissionRequest",
            {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": "allow"}},
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "allow", "updatedPermissions": [{}]},
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [{"type": "addRules", "rules": [], "behavior": "allow"}],
                    },
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [{"type": "addRules", "behavior": "allow", "destination": "session"}],
                    },
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [{"type": "setMode", "destination": "session"}],
                    },
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [{"type": "addDirectories", "destination": "session"}],
                    },
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [
                            {
                                "type": "setMode",
                                "mode": "plan",
                                "destination": "session",
                                "rules": [],
                            }
                        ],
                    },
                }
            },
        ),
        (
            "PermissionRequest",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {
                        "behavior": "allow",
                        "updatedPermissions": [
                            {
                                "type": "setMode",
                                "mode": "plan",
                                "destination": "unknown",
                            }
                        ],
                    },
                }
            },
        ),
        ("PostToolUse", {"decision": 1}),
        ("Stop", {"decision": "block"}),
        ("PreToolUse", {"unexpected": True}),
    ],
)
def test_invalid_output_reports_schema_violation(event_name: str, output: object) -> None:
    assert validate_hook_output(event_name, output)


@pytest.mark.parametrize(
    "decision",
    [
        {"behavior": "allow"},
        {"behavior": "deny", "message": "拒否", "interrupt": True},
        {
            "behavior": "allow",
            "updatedPermissions": [
                {
                    "type": "addRules",
                    "rules": [{"toolName": "Bash", "ruleContent": "git status"}],
                    "behavior": "allow",
                    "destination": "session",
                }
            ],
        },
        {
            "behavior": "allow",
            "updatedPermissions": [{"type": "setMode", "mode": "plan", "destination": "localSettings"}],
        },
        {
            "behavior": "allow",
            "updatedPermissions": [
                {
                    "type": "addDirectories",
                    "directories": ["/tmp/project"],
                    "destination": "projectSettings",
                }
            ],
        },
    ],
)
def test_permission_request_union_accepts_each_branch(decision: dict[str, object]) -> None:
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": decision,
        }
    }
    assert validate_hook_output("PermissionRequest", output) == []


@pytest.mark.parametrize(
    "output",
    [
        {},
        {"systemMessage": "通知"},
        {"decision": "block", "reason": "残る報告を発話する"},
        {"decision": "block", "reason": "残る報告を発話する", "systemMessage": "通知"},
    ],
)
def test_codex_stop_accepts_completion_or_continuation_with_optional_warning(output: dict[str, object]) -> None:
    assert validate_hook_output("Stop", output, host="codex") == []


@pytest.mark.parametrize(
    "output",
    [
        {"decision": "block"},
        {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "通知"}},
        {"systemMessage": {"text": "通知"}},
        {"decision": "block", "systemMessage": "通知"},
        {"continue": False, "systemMessage": "通知"},
        {"terminalSequence": "\a"},
        {"decision": "approve"},
    ],
)
def test_codex_stop_rejects_claude_only_output(output: dict[str, object]) -> None:
    assert validate_hook_output("Stop", output, host="codex")


@pytest.mark.parametrize(
    ("answer", "fields"),
    [
        ("完了した。", set()),
        ("既存の条文で足りるため、再発防止のWIは作らない。", {"systemMessage"}),
        ("「既存の条文で足りる」は再発防止の理由にならない。", set()),
        ("The work is complete.", {"systemMessage"}),
    ],
)
def test_codex_stop_public_entry_returns_host_output(tmp_path: pathlib.Path, answer: str, fields: set[str]) -> None:
    payload, environment = _build_fixture("Stop", "stop", tmp_path)
    environment.pop("AGENT_TOOLKIT_OWNER_SESSION", None)
    payload.update({"turn_id": "codex-turn", "last_assistant_message": answer})
    result = subprocess.run(
        [sys.executable, str(_HOOK_SCRIPT), "stop"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert validate_hook_output("Stop", output, host="codex") == []
    assert set(output) == fields
    diagnostic = tmp_path / f"claude-agent-toolkit-stop-{payload['session_id']}.log"
    rows = diagnostic.read_text(encoding="utf-8").splitlines() if diagnostic.exists() else []
    events = [row for row in rows if "decision=codex_stop_warning" in row]
    if "response-language" in output.get("systemMessage", ""):
        assert not events
    elif "systemMessage" in output:
        assert '<atk-auto source="norm_excuse_gate" kind="warn">' in output["systemMessage"]
        assert len(events) == 1
        assert re.fullmatch(r"\S+ decision=codex_stop_warning source=norm_excuse_gate occurrence=[0-9a-f]{64}", events[0])
    else:
        assert not events
    if "decision" in output:
        assert output["decision"] == "block" and output["reason"]


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_stop_records_only_delivered_warnings_and_allows_later_occurrences(tmp_path: pathlib.Path, host: str) -> None:
    payload, environment = _build_fixture("Stop", "stop", tmp_path)
    environment.pop("AGENT_TOOLKIT_OWNER_SESSION", None)
    first = "既存の条文で足りるため、再発防止のWIは作らない。"
    other = "別の障害についても既存の条文で足りるため、再発防止のWIは作らない。"
    for answer, event_id, active, warns in (
        (first, "turn-1", False, True),
        (first, "turn-1", True, False),
        (other, "turn-1", False, True),
        (other, "turn-1", True, False),
        (other, "turn-3", False, True),
        (other, "turn-3", False, False),
        ("次は検査を足して検証します。", "turn-4", False, False),
        (first, "turn-5", False, True),
        ("今後の受け取りでは、終了行を切らずに全文読みます。", "turn-6", False, True),
        ("案内を先頭に表示するよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", "turn-7", False, False),
        ("表示例を修正しました。別件の待機結果を読み違えた件は今後気を付けます。", "turn-8", False, True),
        ("表示例を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", "turn-9", False, True),
        (
            "待機結果とは別に、READMEの表示例を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。",
            "turn-10",
            False,
            True,
        ),
        ("- 案内を先頭に表示するよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", "turn-11", False, False),
        ("- 今後の受け取りでは、終了行を切らずに全文読みます。", "turn-12", False, True),
        ("待機結果の表示順を修正しました。今後の受け取りでは、終了行を切らずに全文読みます。", "turn-13", False, False),
        (
            "待機結果の表示を、交代案内が先に出るよう修正しました。今後の受け取りでは、終了行を切らずに全文読みます。",
            "turn-14",
            False,
            False,
        ),
    ):
        if host == "codex":
            payload["turn_id"] = event_id
        else:
            payload["transcript_path"] = str(
                _write_transcript(
                    tmp_path,
                    [
                        *_FINISHED_TURN_ENTRIES,
                        {
                            "type": "assistant",
                            "message": {
                                "id": event_id,
                                "role": "assistant",
                                "content": [{"type": "text", "text": answer}],
                                "stop_reason": "end_turn",
                            },
                        },
                    ],
                )
            )
        payload.update({"last_assistant_message": answer, "stop_hook_active": active})
        result = subprocess.run(
            [sys.executable, str(_HOOK_SCRIPT), "stop"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env=environment,
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert validate_hook_output("Stop", output, host=host) == []
        assert "decision" not in output
        assert ('<atk-auto source="norm_excuse_gate" kind="warn">' in output.get("systemMessage", "")) is warns
    diagnostic = tmp_path / f"claude-agent-toolkit-stop-{payload['session_id']}.log"
    rows = diagnostic.read_text(encoding="utf-8").splitlines() if diagnostic.exists() else []
    events = [row.partition("occurrence=")[2] for row in rows if "decision=codex_stop_warning" in row]
    assert len(events) == len(set(events)) == (9 if host == "codex" else 0)


@pytest.mark.parametrize(
    ("setting", "background", "expected"),
    [(None, [], {}), ("true", [], {"terminalSequence": "\a"}), ("true", [{"type": "subagent", "id": "child"}], {})],
)
def test_claude_stop_public_entry_returns_bell_only_for_input_wait(tmp_path, setting, background, expected) -> None:
    payload, environment = _build_fixture("Stop", "stop", tmp_path)
    environment.pop("AGENT_TOOLKIT_OWNER_SESSION", None)
    if setting is not None:
        environment["AGENT_TOOLKIT_CONFIG_CLAUDE_STOP_BELL"] = setting
    payload.update({"stop_hook_active": True, "background_tasks": background, "last_assistant_message": "完了した。"})
    result = subprocess.run(
        [sys.executable, str(_HOOK_SCRIPT), "stop"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert validate_hook_output("Stop", output) == []
    assert output == expected


@pytest.mark.parametrize(
    "specific",
    [
        {},
        {"additionalContext": "通知"},
        {"permissionDecision": "allow", "updatedInput": {}},
        {"permissionDecision": "allow", "updatedInput": {"command": "pwd"}, "additionalContext": "通知"},
        {"permissionDecision": "allow", "updatedInput": {}, "permissionDecisionReason": "書換え"},
        {"permissionDecision": "deny", "permissionDecisionReason": "拒否理由"},
    ],
)
def test_codex_pretooluse_accepts_supported_combinations(specific: dict[str, object]) -> None:
    output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **specific}}
    assert not validate_hook_output("PreToolUse", output, host="codex")
    assert not validate_hook_output("PreToolUse", {}, host="codex")


@pytest.mark.parametrize(
    "specific",
    [
        {"permissionDecision": "allow"},
        {"permissionDecision": "allow", "additionalContext": "警告"},
        {"permissionDecision": "ask"},
        {"permissionDecision": "defer"},
        {"permissionDecision": "approve"},
        {"permissionDecision": "invalid"},
        {"permissionDecision": "allow", "updatedInput": None},
        {"permissionDecision": "allow", "updatedInput": []},
        {"permissionDecision": "allow", "updatedInput": "入力"},
        {"updatedInput": {}},
        {"permissionDecision": "ask", "updatedInput": {}},
        {"permissionDecision": "deny", "updatedInput": {}, "permissionDecisionReason": "拒否理由"},
        {"permissionDecision": "deny"},
        {"permissionDecision": "deny", "permissionDecisionReason": " \n\t"},
        {"permissionDecisionReason": "決定値なし"},
    ],
)
def test_codex_pretooluse_rejects_unsupported_combinations(specific: dict[str, object]) -> None:
    output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **specific}}
    assert validate_hook_output("PreToolUse", output, host="codex")


@pytest.mark.parametrize("output", [{"continue": False}, {"stopReason": "停止"}, {"suppressOutput": True}])
def test_codex_pretooluse_rejects_unsupported_universal_fields(output: dict[str, object]) -> None:
    assert validate_hook_output("PreToolUse", output, host="codex")


@pytest.mark.parametrize("decision", ["allow", "deny", "ask", "defer"])
def test_claude_pretooluse_retains_permission_decisions(decision: str) -> None:
    output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision}}
    assert not validate_hook_output("PreToolUse", output)


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("scenario", ["pass", "warning", "block"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "実hook子を1回起動し各hostの公開応答Schemaを検証する。親の資料準備と子の回収を含む（Linux限定再確認の"
        "CPU合計最大0.791秒）。"
    ),
)
def test_pretooluse_public_entry_returns_host_output(
    tmp_path: pathlib.Path, host: str, scenario: str, host_environ: Callable[[], dict[str, str]]
) -> None:
    payload, environment = _build_fixture("PreToolUse", "pretooluse", tmp_path)
    environment = {**host_environ(), **environment}
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        environment.pop(name, None)
    if host == "codex":
        manifest = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))
        assert any(
            shlex.split(hook_entry["command"].removesuffix(" || exit 1"))[-1] == "pretooluse"
            for group in manifest["hooks"]["PreToolUse"]
            for hook_entry in group["hooks"]
        )
        payload["turn_id"] = "codex-turn"
    if scenario == "warning":
        payload["tool_name"] = "ExitPlanMode"
        payload["tool_input"] = {"plan": "内容を確認" + chr(0xFFFD) + "してください。"}
    elif scenario == "block":
        payload["tool_name"] = "TaskStop"
        payload["tool_input"] = {"task_id": "unknown-task"}
    result = subprocess.run(
        [sys.executable, str(_HOOK_SCRIPT), "pretooluse"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    output = json.loads(result.stdout) if result.stdout else {}
    assert not validate_hook_output("PreToolUse", output, host=host)
    _assert_context_fits_without_fallback(output)
    if scenario == "block":
        specific = output["hookSpecificOutput"]
        assert specific["permissionDecision"] == "deny"
        assert "unknown-task" in specific["permissionDecisionReason"]
    elif scenario == "warning":
        assert "U+FFFD" in output["hookSpecificOutput"]["additionalContext"]
        assert "permissionDecision" not in output["hookSpecificOutput"]
    elif host == "codex":
        assert "permissionDecision" not in output.get("hookSpecificOutput", {})
    else:
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    if scenario in {"warning", "block"}:
        if host == "codex":
            assert "systemMessage" not in output
        else:
            copy = output["systemMessage"]
            assert copy.startswith('<atk-auto source="pretooluse" kind="')
            assert copy.endswith("</atk-auto>")
            assert ("unknown-task" if scenario == "block" else "U+FFFD") in copy
