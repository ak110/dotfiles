import datetime
import io
import json
import os
import pathlib
import sys
import time
from typing import Any

import pytest

from agent_toolkit import hook
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import auto_sweep, finished_sessions
from agent_toolkit._common import session_state
from agent_toolkit._hooks import antigravity, host, notice, notice_render, rules_context, stop, transcript_scan, work_contract
from agent_toolkit._hooks.antigravity import _Response
from agent_toolkit._hooks.pretooluse import dispatch
from agent_toolkit._hooks.pretooluse.decision import Decision
from agent_toolkit._testing import git_repository


@pytest.fixture(autouse=True)
def _isolate_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity.session_activity, "record_activity", lambda *args, **kwargs: None)


def _payload(tmp_path: pathlib.Path, **kwargs: Any) -> dict[str, Any]:
    return {
        "conversationId": "agy-test-conversation",
        "workspacePaths": [str(tmp_path)],
        "transcriptPath": str(tmp_path / "transcript.jsonl"),
        "modelName": "gemini-4-argon-medium",
        **kwargs,
    }


def _run(payload: dict[str, Any], event: str, capsys: pytest.CaptureFixture[str]) -> dict:
    assert antigravity.main(json.dumps(payload), event=event) == 0
    return json.loads(capsys.readouterr().out)


def _run_entry(payload: dict, event: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> dict:
    with io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()), encoding="utf-8") as stdin, monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", stdin)
        assert hook.main(["antigravity", event]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("tool", "args", "name", "field", "expected"),
    [
        ("run_command", {"CommandLine": '"echo ok"'}, "Bash", "command", "echo ok"),
        ("read_file", {"Path": '"/example/a.py"'}, "Read", "file_path", "/example/a.py"),
        ("write_file", {"Content": '"本文"'}, "Write", "content", "本文"),
        ("write_file", {"Content": '"1"'}, "Write", "content", "1"),
        ("edit_file", {"Replacement": '"新しい本文"'}, "Edit", "new_string", "新しい本文"),
        (
            "edit_file",
            {"Edits": '[{"Target": "前", "Replacement": "後"}]'},
            "MultiEdit",
            "edits",
            [{"old_string": "前", "new_string": "後"}],
        ),
        (
            "ask_question",
            {"questions": '[{"question":"質問"}]'},
            "AskUserQuestion",
            "questions",
            [{"question": "質問", "options": []}],
        ),
        ("invoke_subagent", {"Prompt": '"調査せよ"'}, "Agent", "prompt", "調査せよ"),
        ("manage_subagents", {"Action": '"stop"', "SubagentId": '"child-1"'}, "TaskStop", "agent_id", "child-1"),
        ("manage_task", {"Action": "cancel", "TaskId": "task-1"}, "TaskStop", "task_id", "task-1"),
    ],
)
def test_normalize_protojson(tmp_path: pathlib.Path, tool: str, args: dict, name: str, field: str, expected: object) -> None:
    raw = _payload(tmp_path, toolCall={"name": tool, "args": args, "result": '{"stdout":"本文"}'})
    normalized = antigravity.normalize_payload(raw, "PreToolUse")
    assert normalized["tool_name"] == name
    assert normalized["tool_input"][field] == expected
    assert normalized["session_id"] == raw["conversationId"]
    assert normalized["tool_response"] == {"stdout": "本文"}
    assert host.is_antigravity_payload(normalized)
    assert not host.is_codex_payload({**normalized, "prompt": "本文"})


@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("[伏せた秘匿値: MYCORP_API_KEY]", "値の元の場所"),
        ("\ufffd", "U+FFFD"),
        ("x\n</content>\n</invoke>\n", "ツール境界タグ"),
    ],
)
def test_every_edit_form_is_checked(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    several: bool,
    written: str,
    expected: str,
) -> None:
    monkeypatch.setenv("MYCORP_API_KEY", "fx-corp-31")
    path = tmp_path / "a.py"
    path.write_text("first\nlast\n", encoding="utf-8")
    edit = {"Target": "last\n", "Replacement": written}
    args = {"Edits": [{"Target": "first", "Replacement": "1"}, edit]} if several else edit
    raw = _payload(tmp_path, toolCall={"name": "edit_file", "args": {"Path": str(path), **args}})
    response = _run(raw, "PreToolUse", capsys)
    pending = session_state.read_state(raw["conversationId"]).get(antigravity.PENDING_CONTEXTS)
    assert expected in json.dumps([response, pending], ensure_ascii=False)


def test_real_pretooluse_blocks_pattern_kill(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _payload(tmp_path, toolCall={"name": "run_command", "args": {"CommandLine": '"pkill -f worker"'}})
    result = _run(raw, "PreToolUse", capsys)
    assert result["decision"] == "deny"
    assert "pkill" in result["reason"]


@pytest.mark.parametrize("response", [_Response(2, {}, ""), _Response(0, {"decision": "block", "reason": ""}, "")])
def test_pretooluse_denial_without_reason_reports_next_action(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, response: _Response
) -> None:
    monkeypatch.setattr(antigravity, "_invoke", lambda *_: response)
    result = _run(_payload(tmp_path), "PreToolUse", capsys)
    assert result["decision"] == "deny"
    assert "理由を返さず" in result["reason"]
    assert "本題は" in result["reason"] and "「作業中の不具合の登録区分」" in result["reason"]
    assert "報告してください" not in result["reason"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [(_Response(2, {"reason": "理由"}, "診断"), "診断"), (_Response(0, {"decision": "deny", "reason": "理由"}, ""), "理由")],
)
def test_pretooluse_denial_preserves_inner_reason(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    response: _Response,
    expected: str,
) -> None:
    monkeypatch.setattr(antigravity, "_invoke", lambda *_: response)
    assert _run(_payload(tmp_path), "PreToolUse", capsys) == {"decision": "deny", "reason": expected}


def test_session_start_defers_context(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _payload(tmp_path)
    assert _run(raw, "SessionStart", capsys) == {}
    state = session_state.read_state(raw["conversationId"])
    assert state["agy_cwd"] == str(tmp_path)
    assert state[antigravity.PENDING_CONTEXTS]
    delivered = _run(raw, "PreInvocation", capsys)
    assert any("agent-toolkit" in step["ephemeralMessage"] for step in delivered["injectSteps"])
    assert _run(raw, "PostInvocation", capsys) == {}


def _policy(rule: str) -> str:
    return f"""---
target_repo: github.com/example/demo
type: awi
source: add-awi-by-user
state: inbox
---

# 作業

### 先行適用

- 対象: agent-toolkit
- 根拠: 誤報を防ぐ
- 指示: {rule}
- 解除: agent-toolkit 3.0.0
"""


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("interruption", [None, ValueError, KeyboardInterrupt])
def test_start_policies_are_delivered_once_with_the_first_utterance(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: bool,
    interruption: type[BaseException] | None,
) -> None:
    kept, revised = "2026/12/20261213-111111-001.md", "2026/12/20261213-111111-002.md"
    files = {kept: _policy("集計日を書く"), revised: _policy("締め日を書く")}
    notes = git_repository.init_repository(tmp_path / "notes", files=files, commit_message="投入")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    raw = _payload(tmp_path)

    def speak(index: int) -> list[str]:
        step = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": index, "content": "集計してください"}
        pathlib.Path(raw["transcriptPath"]).write_text(json.dumps(step), encoding="utf-8")
        steps = _run_entry(raw, "PreInvocation", capsys, monkeypatch).get("injectSteps", [])
        return [step["ephemeralMessage"] for step in steps if "先行適用" in step["ephemeralMessage"]]

    def revise(rule: str) -> None:
        (notes / revised).write_text(_policy(rule), encoding="utf-8")
        git_repository.commit_all(notes, "訂正")

    assert _run_entry(raw, "SessionStart", capsys, monkeypatch) == {}
    if changed:
        revise("締め時刻を書く")
    if interruption is not None:

        def interrupted(*_: object) -> _Response:
            raise interruption

        with monkeypatch.context() as patched:
            patched.setattr(antigravity, "_invoke", interrupted)
            if interruption is KeyboardInterrupt:
                with pytest.raises(KeyboardInterrupt):
                    speak(1)
            else:
                assert not speak(1)
    delivered = speak(2)
    assert "全件" in delivered[0] and sum("集計日を書く" in text for text in delivered) == 1
    assert len(delivered) == 1 + changed
    if changed:
        assert "差分" in delivered[1] and "締め時刻を書く" in delivered[1]
    revise("締め日時を書く")
    (later,) = speak(3)
    assert "差分" in later and "締め日時を書く" in later and "集計日を書く" not in later


def test_session_start_leaves_expired_states_to_one_daily_worker(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    protected = finished_sessions.protected_state_sessions
    monkeypatch.delenv(auto_sweep.DISABLE_AUTOMATIC_SWEEP_ENV)
    monkeypatch.setattr(auto_sweep, "_start_worker", lambda: calls.append("worker"))
    monkeypatch.setattr(finished_sessions, "protected_state_sessions", lambda: calls.append("scan") or protected())
    stale = _aged_state("stale", days=15)
    automated = _aged_state("automated", days=2, automated=True)
    manual = _aged_state("manual", days=2)

    assert _run(_payload(tmp_path), "SessionStart", capsys) == {}
    assert calls == ["worker"]
    managed_temp.sweep_managed_temp(now=datetime.datetime.now(datetime.UTC), force=True)
    assert calls == ["worker"]
    assert stale.exists()

    auto_sweep._run_worker()
    assert calls == ["worker", "scan"]
    assert not stale.exists() and not automated.exists()
    assert manual.exists() and session_state.state_path("agy-test-conversation").exists()

    assert _run(_payload(tmp_path, conversationId="second"), "SessionStart", capsys) == {}
    assert calls == ["worker", "scan"]


def _aged_state(session_id: str, *, days: int, automated: bool = False) -> pathlib.Path:
    assert session_state.update_state(session_id, session_state.set_automated_session if automated else lambda _: {"a": 1})
    path = session_state.state_path(session_id)
    then = time.time() - days * 24 * 60 * 60
    os.utime(path, (then, then))
    return path


def test_preinvocation_reads_user_once(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _payload(tmp_path)
    pathlib.Path(raw["transcriptPath"]).write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "step_index": 9,
                "content": "<USER_REQUEST>\nユーザーの要求\n</USER_REQUEST>\n<metadata>付随情報</metadata>",
            }
        ),
        encoding="utf-8",
    )
    received: list[dict] = []

    def invoke(module_name: str, payload: dict) -> _Response:
        received.append(payload)
        assert module_name == "user_prompt_submit"
        return _Response(0, {"hookSpecificOutput": {"additionalContext": "入力の通知"}}, "")

    monkeypatch.setattr(antigravity, "_invoke", invoke)
    assert _run(raw, "PreInvocation", capsys) == {"injectSteps": [{"ephemeralMessage": "入力の通知"}]}
    assert received[0]["prompt"] == "ユーザーの要求"
    assert received[0]["source"] == "user"
    assert _run(raw, "PreInvocation", capsys) == {}
    assert len(received) == 1


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_tool_notices_arrive_at_postinvocation(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, event: str
) -> None:

    def invoke(*_args: Any, **_kwargs: Any) -> _Response:
        return _Response(0, {"hookSpecificOutput": {"additionalContext": "警告本文"}}, "")

    monkeypatch.setattr(antigravity, "_invoke", invoke)
    raw = _payload(tmp_path, toolCall={"name": "run_command", "args": {"CommandLine": "echo ok"}})
    assert _run(raw, event, capsys) == ({"decision": "allow"} if event == "PreToolUse" else {})
    assert _run(raw, "PostInvocation", capsys) == {"injectSteps": [{"ephemeralMessage": "警告本文"}]}
    assert _run(raw, "PostInvocation", capsys) == {}


@pytest.mark.parametrize("body", [{}, {"hookSpecificOutput": {"permissionDecision": "allow"}}])
def test_pretooluse_pass_has_required_native_decision(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, body: dict
) -> None:
    monkeypatch.setattr(antigravity, "_invoke", lambda *_args: _Response(0, body, ""))
    raw = _payload(tmp_path, toolCall={"name": "run_command", "args": {"CommandLine": "echo ok"}})
    assert _run(raw, "PreToolUse", capsys) == {"decision": "allow"}


@pytest.mark.parametrize("continuing", [False, True])
def test_real_stop_allows_response_with_language_warning(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], continuing: bool
) -> None:
    raw = _payload(tmp_path, terminationReason="NO_TOOL_CALL")
    assert session_state.update_state(raw["conversationId"], lambda state: {**state, antigravity.STOP_CONTINUING: continuing})
    pathlib.Path(raw["transcriptPath"]).write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 1,
                "content": "I have completed all the requested changes and verified the implementation successfully.",
            }
        ),
        encoding="utf-8",
    )
    result = _run(raw, "Stop", capsys)
    assert result["decision"] == "allow"
    assert not session_state.read_state(raw["conversationId"]).get(antigravity.STOP_CONTINUING)
    assert _run({**raw, "terminationReason": "USER_CANCELED"}, "Stop", capsys) == {"decision": "allow"}


def test_real_stop_skips_claude_code_only_waits_and_requests(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _payload(tmp_path, terminationReason="NO_TOOL_CALL")
    pathlib.Path(raw["transcriptPath"]).write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": "完了した。"}), encoding="utf-8"
    )
    claude_code_only = []
    monkeypatch.setattr(transcript_scan, "wait_for_end_turn", lambda *_args, **_kwargs: claude_code_only.append("wait"))
    for name in ("cleanup", "enqueue"):
        monkeypatch.setattr(stop, name, lambda *_args, _name=name: claude_code_only.append(_name))
    assert _run(raw, "Stop", capsys)["decision"] == "allow"
    assert not claude_code_only


@pytest.mark.parametrize("reason", ["NO_TOOL_CALL", "USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"])
def test_stop_permission_has_required_native_decision(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    monkeypatch.setattr(antigravity, "_invoke", lambda *_args: _Response(0, {}, ""))
    assert _run(_payload(tmp_path, terminationReason=reason), "Stop", capsys) == {"decision": "allow"}


@pytest.mark.parametrize("encoded", [True, False])
def test_native_subagent_prompt_points_to_entry_without_rules(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], encoded: bool
) -> None:
    prompt = json.dumps("調査せよ") if encoded else "調査せよ"
    raw = _payload(tmp_path, toolCall={"name": "invoke_subagent", "args": {"Prompt": prompt}})
    result = _run(raw, "PreToolUse", capsys)
    assert result["decision"] == "allow"
    assert "overwrite" in result, result
    rewritten = result["overwrite"]["Prompt"]
    rewritten = json.loads(rewritten) if encoded else rewritten
    assert rewritten.startswith("調査せよ")
    assert notice_render.subagent_entry(playbook=str(rules_context.SUBAGENT_PLAYBOOK_PATH)).body in rewritten
    assert 'kind="rules-' not in rewritten


def test_hook_entry_accepts_host_and_event(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _payload(tmp_path, toolCall={"name": "run_command", "args": {"CommandLine": "pkill -f worker"}})
    assert _run_entry(raw, "PreToolUse", capsys, monkeypatch)["decision"] == "deny"


@pytest.mark.parametrize("event", ["PreToolUse", "Stop", "PreInvocation", "PostInvocation"])
@pytest.mark.parametrize("failure", ["import", "handler"])
def test_hook_entry_failure_preserves_host_contract(tmp_path, capsys, monkeypatch, event, failure) -> None:
    if failure == "import":
        monkeypatch.setitem(sys.modules, antigravity.__name__, None)
        expected = "ModuleNotFoundError"
    else:

        def fail(_payload, *, event):
            raise RuntimeError(f"故障注入: {event}")

        monkeypatch.setattr(antigravity, "main", fail)
        expected = f"故障注入: {event}"
    result = _run_entry(_payload(tmp_path), event, capsys, monkeypatch)
    if event in {"PreToolUse", "Stop"}:
        assert result["decision"] == "allow"
        warning = result["reason"]
    else:
        (step,) = result["injectSteps"]
        warning = step["ephemeralMessage"]
    assert 'source="hook" kind="warn"' in warning
    assert expected in warning


def test_invalid_session_id_never_selects_state_path(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="conversationId"):
        antigravity.main(json.dumps(_payload(tmp_path, conversationId="../escape")), event="SessionStart")


def test_native_children_are_owned_and_reconciled(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _payload(
        tmp_path,
        toolCall={
            "name": "invoke_subagent",
            "args": {"Prompt": "調査せよ"},
            "result": 'Created the following subagent:\n{\n"conversationId": "child-1"\n}',
        },
    )
    assert _run(raw, "PostToolUse", capsys) == {}
    state = session_state.read_state(raw["conversationId"])
    assert state[antigravity.NATIVE_SUBAGENTS] == ["child-1"]
    raw["toolCall"] = {"name": "manage_subagents", "args": {"Action": "list"}, "result": "You have 0 active subagent(s):\n[]"}
    assert _run(raw, "PostToolUse", capsys) == {}
    state = session_state.read_state(raw["conversationId"])
    assert not state[antigravity.NATIVE_SUBAGENTS]


def test_post_tool_error_is_injected_into_next_invocation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = tmp_path / "work-contract.md"
    contract.write_text("長" * 4001, encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: contract)
    raw = _payload(
        tmp_path, toolCall={"name": "write_file", "args": {"Path": str(contract), "Content": "本文"}, "result": "{}"}
    )
    assert _run(raw, "PostToolUse", capsys) == {}
    steps = _run(_payload(tmp_path), "PreInvocation", capsys)["injectSteps"]
    assert any("作業契約が4000文字を超えています" in step["ephemeralMessage"] for step in steps)


def test_structured_denial_defers_notice_receipts_until_injection(tmp_path, monkeypatch, capsys) -> None:

    def decide(_payload, _tool, _inputs, session_id, **_kwargs):
        warning = notice.warning_formatter("receipt")(
            "付随通知",
            fix="確認せよ",
            cause="cause",
            session_id=session_id,
        )
        notice.stage_delivery(warning, session_id, "operation_skill_delivered_agents", "read-guidance:test", "main")
        return Decision(block="拒否理由", notices=(warning,))

    monkeypatch.setattr(dispatch, "_decide", decide)
    raw = _payload(tmp_path, toolCall={"name": "run_command", "args": {"CommandLine": "echo ok"}})
    session = raw["conversationId"]
    result = _run(raw, "PreToolUse", capsys)
    assert result["decision"] == "deny"
    assert result["reason"].startswith("拒否理由\n\n")
    assert result["reason"].count("全体が実行されていない") == 1
    state = session_state.read_state(session)
    assert not state.get("notice_fingerprints")
    assert not state.get("operation_skill_delivered_agents", {}).get("read-guidance:test")
    result = _run(raw, "PostInvocation", capsys)
    assert "付随通知" in result["injectSteps"][0]["ephemeralMessage"]
    state = session_state.read_state(session)
    assert state["notice_fingerprints"]
    assert state["operation_skill_delivered_agents"]["read-guidance:test"] == ["main"]
    assert _run(raw, "PostInvocation", capsys) == {}


def test_question_answer_keeps_multiline_feedback(tmp_path: pathlib.Path) -> None:
    raw = _payload(
        tmp_path,
        toolCall={
            "name": "ask_question",
            "args": {"questions": '[{"question":"方針は？"}]'},
            "result": "Created At: 時刻\nA1: 一行目\n二行目！！",
        },
    )
    normalized = antigravity.normalize_payload(raw, "PostToolUse")
    assert normalized["tool_response"]["answers"] == {"方針は？": "一行目\n二行目！！"}


def test_native_manual_process_wi_is_observed(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _payload(tmp_path)
    pathlib.Path(raw["transcriptPath"]).write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "step_index": 0,
                "content": "<USER_REQUEST>\n/agent-toolkit:atk-mode process-wi\n</USER_REQUEST>",
            }
        ),
        encoding="utf-8",
    )
    _run(raw, "PreInvocation", capsys)
    assert session_state.read_state(raw["conversationId"])["process_wi_skill_invoked"] is True


def test_manage_task_kill_is_allowed_without_an_ownership_record(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_id = "5ff69175-2cf8-4c9a-9a6f-5301aedb1658/task-999"
    kill = _payload(tmp_path, toolCall={"name": "manage_task", "args": {"Action": "kill", "TaskId": task_id}})
    assert _run(kill, "PreToolUse", capsys) == {"decision": "allow"}


@pytest.mark.parametrize(
    ("tool", "args", "field"),
    [
        ("invoke_subagent", {"TypeName": '"research"', "Prompt": '"調査せよ"'}, "Prompt"),
        ("run_workflow", {"Description": '"調査"', "ScriptPath": '"/work/flow.py"'}, "Description"),
    ],
)
def test_native_launch_by_a_delegate_is_denied_until_it_states_a_reason(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, str],
    field: str,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner")
    denied = _run(_payload(tmp_path, toolCall={"name": tool, "args": args}), "PreToolUse", capsys)
    assert denied["decision"] == "deny" and "`atk agents start`" in denied["reason"]
    stated = {**args, field: json.dumps("調査せよ\nAgentを使う理由: 全部の候補が枠切れ")}
    allowed = _run(_payload(tmp_path, toolCall={"name": tool, "args": stated}), "PreToolUse", capsys)
    assert allowed["decision"] == "allow"
