import json
import pathlib

import pytest

from agent_toolkit._atk.wi import process_loop_control
from agent_toolkit._atk.wi import process_loop_log as loop_log
from agent_toolkit._common import session_state
from agent_toolkit._common.process_loop_session import REPORT_SAVED_AT_KEY
from agent_toolkit._common.send_to_user import COMPLETION_ENDING
from agent_toolkit._hooks import stop
from agent_toolkit._hooks.stop_test import _replace_checks, _set_state_directory
from agent_toolkit._testing.helpers import _write_transcript


def _codex_stop_payload(session_id: str, transcript: pathlib.Path) -> str:
    return json.dumps({"session_id": session_id, "turn_id": "turn-1", "transcript_path": str(transcript)})


def test_codex_run_skill_session_warns_until_report_is_saved(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.wi import add as wi_add  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi.add_reports import RunReportGap  # pylint: disable=import-outside-toplevel
    from agent_toolkit._common import mcp_environment  # pylint: disable=import-outside-toplevel

    _set_state_directory(monkeypatch, tmp_path)
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": "my-skill"}))
    _replace_checks(monkeypatch, {"response_language_advisor": ("approve", "")})
    saved = {"value": False}
    monkeypatch.setattr(
        wi_add,
        "check_run_report_sync",
        lambda *_args, **_kwargs: None if saved["value"] else RunReportGap("報告用UWIが無い", {}, confirmed_unsynced=True),
    )
    transcript = _write_transcript(tmp_path, [])

    blocked = stop.evaluate(_codex_stop_payload("codex-run-skill", transcript))
    saved["value"] = True
    approved = stop.evaluate(_codex_stop_payload("codex-run-skill", transcript))

    assert "decision" not in blocked
    assert "報告用UWI" in str(blocked["systemMessage"])
    assert not approved


@pytest.mark.parametrize(
    "boundary",
    [
        "complete",
        "feedback",
        "plain",
        "failed-delivery",
        "saved-only",
        "ordinary-save",
        "wait",
        "interrupt",
        "abort",
        "resume",
        "compact",
        "exit",
        "dry-run",
        "other-uwi",
        "active-agent",
        "delegate",
        "codex",
        "codex-exit",
        "codex-ordinary",
        "codex-interrupt",
        "codex-exec",
        "codex-exec-exit",
        "codex-async-save",
        "codex-multi-save",
        "codex-stale-save",
        "codex-previous-log",
        "codex-previous-state",
        "codex-wrong-turn",
        "guidance-only",
        "codex-guidance",
    ],
)
def test_process_loop_report_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, boundary: str) -> None:
    # 実例の行12、9866～9867、9950～9959を匿名化して縮約した。  # pyfltr: allow-comment
    ordinary = boundary in {"ordinary-save", "other-uwi", "codex-ordinary"}
    question_type = "post-approval" if ordinary else "report"
    report_body = tmp_path / "report.md"
    marker = "" if ordinary or boundary in {"guidance-only", "codex-guidance"} else "completion_report: true\n"
    # 判定は保存済みのWIを読み、原稿は保存後に消えていても結果を変えない。  # pyfltr: allow-comment
    saved_entry = tmp_path / "notes" / "20000101-010101-001.md"
    saved_entry.parent.mkdir()
    saved_entry.write_text(f"---\ntype: uwi\n{marker}question_type: report\n---\n\n# 報告: 作業結果\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    command = (
        f"cd /workspace && /toolkit/scripts/atk wi add --type=uwi --question-type={question_type} --body-file {report_body}"
    )
    saved = "1件をinboxへ投入した" if ordinary else "1件を報告として保存した"
    if boundary == "dry-run":
        command += " --dry-run"
    records: list[dict[str, object]] = [
        {"type": "user", "message": {"content": '<atk-auto source="process-loop" kind="goal">巡回</atk-auto>'}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Bash", "id": "save", "input": {"command": command}}]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "save", "is_error": False, "content": ""}]},
            "toolUseResult": {
                "stdout": f"警告: 表記を確認する\n成功: {saved}\n  ~/notes/20000101-010101-001.md",
                "interrupted": False,
            },
        },
    ]
    report_name = "20000101-010101-002.md" if boundary == "other-uwi" else "20000101-010101-001.md"
    failed_delivery = boundary == "failed-delivery"
    records.extend(
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                            "id": "deliver",
                            "input": {"message": f"報告用UWI: {report_name}\n以上で、このセッションの作業は全て終わった。"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "deliver", "is_error": failed_delivery}]},
                "toolUseResult": json.dumps({"ok": not failed_delivery}),
            },
        ]
    )
    if boundary in {"plain", "saved-only", "ordinary-save"}:
        del records[-2:]
    plain_report = f"## 作業完了報告\n報告用UWI: {report_name}\n\n{COMPLETION_ENDING}"
    if boundary in {"plain", "ordinary-save"}:
        records.append(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": plain_report}]},
            }
        )
    if boundary == "feedback":
        records.append({"type": "user", "isMeta": True, "message": {"content": "Stop hook feedback: 終了操作を実行せよ。"}})
    if boundary == "interrupt":
        records.append({"type": "user", "message": {"content": "[Request interrupted by user]"}})
    if boundary == "compact":
        records.extend(
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "mcp__plugin_agent-toolkit_agents_server__compact_conversation",
                                "id": "compact",
                                "input": {"resume": True},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "compact", "is_error": False}]},
                    "toolUseResult": '{"ok":true}',
                },
            ]
        )
    if boundary == "exit":
        records.extend(
            [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Bash", "id": "exit", "input": {"command": "atk agents-exit-session"}}
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "tool_use_id": "exit", "content": '{"exit_session_invoked":true}'}]
                    },
                },
            ]
        )
    records.append(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "待機中: child" if boundary == "wait" else "…"}]},
        }
    )
    if boundary.startswith("codex"):
        records = [{"type": "event_msg", "payload": {"type": "user_message", "message": "巡回"}}]
        commands = [("save", command, f"成功: {saved}\n  ~/notes/20000101-010101-001.md")]
        if boundary.endswith("-exit"):
            commands.append(("exit", "atk agents-exit-session", '{"exit_session_invoked":true}'))
        for call_id, cmd, stdout in commands:
            if boundary.startswith("codex-exec"):
                call = {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "input": f"text(await tools.exec_command({{cmd: {json.dumps(cmd)}, yield_time_ms: 1000}}));",
                }
                response = {
                    "type": "custom_tool_call_output",
                    "output": [
                        {"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
                        {"type": "input_text", "text": json.dumps({"exit_code": 0, "output": stdout})},
                    ],
                }
            else:
                call = {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": cmd})}
                response = {"type": "function_call_output", "output": f"Process exited with code 0\nOutput:\n{stdout}"}
            records.extend({"type": "response_item", "payload": {**item, "call_id": call_id}} for item in (call, response))
    if boundary in {"codex-async-save", "codex-multi-save", "codex-stale-save"}:
        records = [
            {"type": "event_msg", "timestamp": "2026-11-23T00:00:00Z", "payload": {"type": "task_started", "turn_id": "turn"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "launch",
                    "input": f"text(await tools.exec_command({{cmd: {json.dumps(command)}}}));",
                },
            },
        ]
        success = json.dumps({"exit_code": 0, "output": f"成功: {saved}\n  ~/notes/20000101-010101-001.md"})
        if boundary == "codex-multi-save":
            records[1] = {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "launch",
                    "input": (
                        'text(await tools.exec_command({cmd: "true"}));'
                        f"text(await tools.exec_command({{cmd: {json.dumps(command)}}}));"
                        'text(await tools.exec_command({cmd: "true"}));'
                    ),
                },
            }
            output = [
                {"type": "input_text", "text": line}
                for line in ("Script completed\n", "先行結果", success, "別の結果", "最終行")
            ]
        else:
            records.extend(
                [
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call_output",
                            "call_id": "launch",
                            "output": [
                                {"type": "input_text", "text": "Script completed\n"},
                                {"type": "input_text", "text": '{"session_id":123}'},
                            ],
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "custom_tool_call",
                            "name": "exec",
                            "call_id": "poll",
                            "input": 'text(await tools.write_stdin({session_id:123, chars:""}));',
                        },
                    },
                ]
            )
            output = [{"type": "input_text", "text": "Script completed\n"}, {"type": "input_text", "text": success}]
        records.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "launch" if boundary == "codex-multi-save" else "poll",
                    "output": output,
                },
            }
        )
        saved_at = 1795391999 if boundary == "codex-stale-save" else 1795392001
        assert session_state.update_state("coordinator", lambda state: {**state, REPORT_SAVED_AT_KEY: saved_at})
    if boundary in {"codex-previous-log", "codex-previous-state", "codex-wrong-turn"}:
        if boundary != "codex-previous-log":
            assert session_state.update_state("coordinator", lambda state: {**state, REPORT_SAVED_AT_KEY: 1795392001})
        if boundary == "codex-previous-state":
            records = [{"type": "event_msg", "timestamp": "2026-11-23T00:00:00Z", "payload": {"type": "user_message"}}]
        records.append(
            {
                "type": "event_msg",
                "timestamp": "2026-11-23T00:01:00Z",
                "payload": {
                    "type": "task_started",
                    "turn_id": "not-the-stop-turn" if boundary == "codex-wrong-turn" else "turn",
                },
            }
        )
    if boundary == "codex-interrupt":
        records.append({"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}})
    path = tmp_path / "coordinator.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "coordinator")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    _replace_checks(
        monkeypatch,
        {
            name: ("approve", "")
            for name in stop.CHECK_MODULE_NAMES
            if name not in {"completion_report_gate", "process_loop_exit_gate"}
        },
    )

    abort = tmp_path / "abort"
    if boundary == "abort":
        abort.touch()
    monkeypatch.setattr(loop_log, "abort_path", lambda: abort)
    request = process_loop_control.ResumeRequest("request", "id", "coordinator") if boundary == "resume" else None
    monkeypatch.setattr(process_loop_control, "read_resume_request", lambda: request)
    payload: dict[str, object] = {"session_id": "coordinator", "transcript_path": str(path)}
    if boundary == "plain":
        payload["last_assistant_message"] = plain_report
    if boundary == "active-agent":
        payload["background_tasks"] = [{"id": "child", "type": "local_agent", "status": "running"}]
    if boundary == "delegate":
        payload["agent_id"] = "child"
    if boundary.startswith("codex"):
        payload["turn_id"] = "turn"
    result = stop.evaluate(json.dumps(payload))
    assert "decision" not in result and "continue" not in result
    if boundary in {
        "complete",
        "feedback",
        "plain",
        "failed-delivery",
        "saved-only",
        "codex",
        "codex-exec",
        "codex-async-save",
        "codex-multi-save",
    }:
        assert "atk agents-exit-session" in str(result.get("systemMessage"))
        assert "completion_report_gate" not in str(result.get("systemMessage"))
    else:
        assert "process_loop_exit_gate" not in str(result.get("systemMessage"))


@pytest.mark.parametrize(
    "tasks,crons,expected",
    [
        ([], None, "{request}"),
        ([], [], "{request}"),
        (None, None, "unknown:{request}"),
        ([{"type": "bash"}], None, "unknown"),
        ([{}], None, "unknown"),
        ([], [{"id": "c1", "schedule": "*/30 * * * *", "recurring": True, "prompt": "p"}], "crons:{request}"),
        ([{"type": "bash"}], [{"id": "c1"}], "unknown"),
    ],
)
def test_rotation_exit_verdict_requires_explicit_empty_snapshot(monkeypatch, tmp_path, tasks, crons, expected):
    request = tmp_path / "request-session.txt"
    verdict = tmp_path / "rotation-verdict-session.txt"
    value = "rotation:" + "a" * 32 + ":waiting"
    request.write_text(value, encoding="utf-8")
    verdict.write_text(value, encoding="utf-8")
    monkeypatch.setattr(stop, "function_hook_paths", lambda _session: (tmp_path / "marker-session.txt", request))
    monkeypatch.setattr(stop, "is_main_agent_context", lambda payload: not payload.get("agent_id"))
    payload = {"background_tasks": tasks} if crons is None else {"background_tasks": tasks, "session_crons": crons}
    stop._rotation_exit_verdict("session", payload, stop._rotation_exit_snapshot("session", payload))
    assert request.read_text(encoding="utf-8") == value
    assert verdict.read_text(encoding="utf-8") == expected.format(request=value)
    nested = {"background_tasks": [], "agent_id": "child"}
    stop._rotation_exit_verdict("session", nested, stop._rotation_exit_snapshot("session", nested))
    assert verdict.read_text(encoding="utf-8") == expected.format(request=value)


@pytest.mark.parametrize("change", ["next-turn", "next-stop-first", "new-request", "consumed", "missing"])
def test_delayed_stop_cannot_approve_a_changed_rotation_request(monkeypatch, tmp_path, change):
    request = tmp_path / "request-session.txt"
    verdict = tmp_path / "rotation-verdict-session.txt"
    old = f"rotation:{'a' * 32}:waiting:1"
    next_turn = f"rotation:{'a' * 32}:waiting:2"
    new = {"next-turn": next_turn, "next-stop-first": next_turn, "new-request": f"rotation:{'b' * 32}:waiting"}
    request.write_text(old, encoding="utf-8")
    monkeypatch.setattr(stop, "function_hook_paths", lambda _session: (tmp_path / "marker-session.txt", request))
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ())
    monkeypatch.setattr(stop, "_waits_for_input", lambda *_: False)
    monkeypatch.setattr(stop, "_completion_verdict", lambda *_: None)
    payload = json.dumps({"session_id": "session", "background_tasks": []})

    def change_during_stop(_session, _payload, _stages):
        if change == "missing":
            request.unlink()
        else:
            request.write_text(new.get(change, "consumed"), encoding="utf-8")
            if change == "next-stop-first":
                with monkeypatch.context() as new_stop:
                    new_stop.setattr(stop, "_sync_background_snapshot", lambda *_args: None)
                    stop.evaluate(payload)

    monkeypatch.setattr(stop, "_sync_background_snapshot", change_during_stop)
    stop.evaluate(payload)
    if change == "next-stop-first":
        assert verdict.read_text(encoding="utf-8") == next_turn
        return
    assert not verdict.exists()
    if change in new:
        monkeypatch.setattr(stop, "_sync_background_snapshot", lambda *_args: None)
        stop.evaluate(payload)
        assert verdict.read_text(encoding="utf-8") == new[change]


@pytest.mark.parametrize(("crons", "held"), [([{"id": "c1"}], True), ([], False), (None, False)])
def test_exit_request_is_held_while_session_crons_remain(monkeypatch, tmp_path, crons, held):
    request = tmp_path / "request-session.txt"
    request.write_text("requested", encoding="utf-8")
    monkeypatch.setattr(stop, "function_hook_paths", lambda _session: (tmp_path / "marker-session.txt", request))
    monkeypatch.setattr(stop, "CHECK_MODULE_NAMES", ())
    monkeypatch.setattr(stop, "_waits_for_input", lambda *_: False)
    payload: dict[str, object] = {"session_id": "session", "background_tasks": []}
    if crons is not None:
        payload["session_crons"] = crons

    result = stop.evaluate(json.dumps(payload))

    assert request.read_text(encoding="utf-8") == ("consumed" if held else "requested")
    assert (stop.SESSION_CRONS_NOTICE in str(result.get("systemMessage"))) == held
