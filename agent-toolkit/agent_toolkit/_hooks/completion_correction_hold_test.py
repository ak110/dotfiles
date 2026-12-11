import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk import agents_exit_session, completion_correction, managed_temp
from agent_toolkit._common import completion_exit, function_hook_requests, session_state
from agent_toolkit._hooks import agents_server_session_advisor, completion_report_gate, work_contract
from agent_toolkit._hooks.pretooluse import dispatch
from agent_toolkit._testing.helpers import repl_send_to_user_entries

_SESSION = "correction-completion-session"
_LAUNCH = "f" * 32
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_BLOCK = "この完了操作を一度止めた"
_MESSAGE = {"kind": "completion", "message": "作業の確認が終わりました。"}


class CompletionCase:
    def __init__(self, root, monkeypatch):
        self.record = root / "projects" / "repo" / f"{_SESSION}.jsonl"
        self.record.parent.mkdir(parents=True)
        self.record.touch()
        self.contract = managed_temp.resolve_session_temp(_SESSION) / work_contract.RECORD_NAME
        self.correction = self.contract.parent / "correction.md"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
        monkeypatch.setenv(completion_exit.LAUNCH_ENV, _LAUNCH)
        monkeypatch.delenv(completion_exit.DISABLE_ENV, raising=False)
        monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
        self.exit_path = completion_exit.state_path(_LAUNCH)
        assert self.exit_path is not None
        monkeypatch.setattr(agents_exit_session, "identify_current_host", lambda: SimpleNamespace(host="claude", create_time=1))
        monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: ())
        paths = agents_exit_session.function_hook_paths(_SESSION)
        assert paths is not None
        marker, _ = paths
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("ready", encoding="utf-8")

    def append(self, *records):
        with self.record.open("a", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def classify(self, label):
        self.append({"type": "assistant", "message": {"content": [{"type": "text", "text": f"分類: {label}"}]}})

    def turn(self, identifier):
        self.append(
            {"type": "user", "uuid": identifier, "origin": {"kind": "human"}, "message": {"content": "直してください。"}}
        )
        line = len(self.record.read_text(encoding="utf-8").splitlines())
        self.classify("是正")
        self.pending(line)
        return line

    def pending(self, line, *, session=_SESSION, wrap=""):
        self.correction.write_text(f"# 返却ミス\n\n- 出所: `claude:{session}:{line}`\n", encoding="utf-8")
        item = f"- 未処理の是正: 返却ミス（{self.correction}）"
        self.contract.write_text(f"## 完遂事項\n\n{wrap}{item}\n{wrap}", encoding="utf-8")

    def deliver(self, key):
        self.append(*repl_send_to_user_entries(key, _MESSAGE, ok=True))

    def send(self, *, tool=_SEND, arguments=None, **extra):
        payload = {
            "session_id": _SESSION,
            "transcript_path": str(self.record),
            "tool_name": tool,
            "tool_input": _MESSAGE if arguments is None else arguments,
            **extra,
        }
        assert dispatch.main(json.dumps(payload)) == 0

    @staticmethod
    def exit():
        parser = argparse.ArgumentParser()
        agents_exit_session.build_parser(parser)
        assert agents_exit_session.dispatch(parser.parse_args(["--after-completion"])) == 0


@pytest.fixture
def case(tmp_path, monkeypatch):
    return CompletionCase(tmp_path, monkeypatch)


@pytest.mark.parametrize("first", ["send", "exit"])
def test_completion_operations_share_one_hold_per_actual_user_turn(case, capsys, first):
    case.turn("correction-1")
    if first == "send":
        case.send()
        denied = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert denied["permissionDecision"] == "deny"
        assert _BLOCK in denied["permissionDecisionReason"]
        assert "agent-basics:bugfix" in denied["permissionDecisionReason"]
        assert not case.exit_path.exists()
        case.send()
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
        case.deliver("sent-after-hold")
        case.exit()
        assert _BLOCK not in capsys.readouterr().out
    else:
        case.deliver("sent-before-pending")
        case.exit()
        held_exit = capsys.readouterr().out
        assert _BLOCK in held_exit and "送達済みの完了報告は再送せず" in held_exit
        assert not case.exit_path.exists()
        case.send()
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
        case.exit()
        assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"
    case.turn("correction-2")
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_preflight_stop_ordinary_send_and_exit_without_delivery_do_not_claim_hold(case, capsys):
    case.turn("correction-1")
    case.send(tool=_SEND + "_preflight", arguments={"draft": _MESSAGE["message"]})
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedInput"]["ready"] is False
    case.send(arguments={"message": _MESSAGE["message"]})
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    outcome = completion_report_gate.evaluate(
        json.dumps(
            {
                "session_id": _SESSION,
                "last_assistant_message": "## 作業完了報告\n\n以上で、このセッションの作業は全て終わった。",
            }
        )
    )
    assert outcome[0] == "notify" and _BLOCK not in outcome[1]
    case.exit()
    assert _BLOCK not in capsys.readouterr().out and not case.exit_path.exists()
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "condition",
    [
        "processed",
        "reclassified",
        "other-turn",
        "other-session",
        "quoted",
        "without-origin",
        "missing",
        "broken",
        "outside-section",
        "multiple-origins",
        "missing-reference",
        "outside-session",
        "quoted-origin",
        "incomplete-transcript",
    ],
)
def test_uncertain_or_resolved_pending_item_does_not_hold_either_operation(case, capsys, condition):
    line = case.turn("correction-1")
    if condition == "processed":
        case.contract.write_text("## 完遂事項\n\n- 確認して処置を終えた。\n", encoding="utf-8")
    elif condition == "reclassified":
        case.classify("質問")
    elif condition == "other-turn":
        case.turn("correction-2")
        case.pending(line)
    elif condition == "other-session":
        case.pending(line, session="other")
    elif condition == "quoted":
        case.pending(line, wrap="\x60\x60\x60\n")
    elif condition == "without-origin":
        case.contract.write_text("## 完遂事項\n\n- 未処理の是正: 返却ミス（原因の記録）\n", encoding="utf-8")
    elif condition == "missing":
        case.contract.unlink()
    elif condition == "broken":
        case.pending("読めない")
    elif condition == "outside-section":
        case.contract.write_text(case.contract.read_text(encoding="utf-8").replace("## 完遂事項", "## 調査"), encoding="utf-8")
    elif condition == "multiple-origins":
        with case.correction.open("a", encoding="utf-8") as file:
            file.write(f"- 出所: claude:{_SESSION}:{line}\n")
    elif condition == "missing-reference":
        case.correction.unlink()
    elif condition == "outside-session":
        other = case.record.parent / "correction.md"
        other.write_text(case.correction.read_text(encoding="utf-8"), encoding="utf-8")
        case.contract.write_text(f"## 完遂事項\n\n- 未処理の是正: 返却ミス（{other}）\n", encoding="utf-8")
    elif condition == "quoted-origin":
        origin = case.correction.read_text(encoding="utf-8").splitlines()[-1]
        case.correction.write_text(f"# 返却ミス\n\n> {origin}\n", encoding="utf-8")
    elif condition == "incomplete-transcript":
        with case.record.open("a", encoding="utf-8") as file:
            file.write("{ incomplete")
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    if condition != "incomplete-transcript":
        case.deliver("sent")
        case.exit()
        assert _BLOCK not in capsys.readouterr().out
        assert completion_exit.read_state(case.exit_path)["status"] == "requested"


def test_skill_call_alone_does_not_clear_positive_pending_record(case, capsys):
    case.turn("correction-1")
    case.append(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "name": "Skill", "id": "bugfix", "input": {"skill": "agent-basics:bugfix"}}]
            },
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "bugfix", "is_error": False}]}},
    )
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_simultaneous_send_and_explicit_exit_cannot_both_claim(case, capsys):
    case.turn("correction-1")
    case.deliver("sent")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(case.send), pool.submit(case.exit)]
        for future in futures:
            future.result(timeout=5)
    out = capsys.readouterr().out
    assert out.count(_BLOCK) == 1
    assert case.exit_path.exists() == ('"permissionDecision": "deny"' in out)


def test_actual_body_reference_is_held_before_delivery_and_reusable_after_resolution(case, capsys):
    case.turn("correction-1")
    reference = "rejected-send-to-user-ref_test"
    body = case.contract.parent / reference / "message.md"
    body.parent.mkdir()
    body.write_text(_MESSAGE["message"], encoding="utf-8")
    case.send(arguments={"kind": "completion", "body_ref": "unknown"})
    denied = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny" and _BLOCK not in denied["permissionDecisionReason"]
    case.send(arguments={"kind": "completion", "body_ref": reference})
    denied = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny" and _BLOCK in denied["permissionDecisionReason"]
    case.contract.write_text("## 完遂事項\n\n- 原因を修正し回帰試験を確認した。\n", encoding="utf-8")
    case.send(arguments={"kind": "completion", "body_ref": reference})
    allowed = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert allowed["permissionDecision"] == "allow"
    assert allowed["updatedInput"]["message"] == _MESSAGE["message"]
    case.deliver("sent-after-resolution")
    case.exit()
    assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"


@pytest.mark.parametrize(
    "host_input",
    [{"turn_id": "codex"}, {"runtime": "agy"}, {"runtime": "unobservable"}, {"agent_id": "child"}, {"transcript_path": ""}],
)
def test_other_hosts_and_child_keep_existing_decision_without_consuming_hold(case, capsys, host_input):
    case.turn("correction-1")
    case.send(**host_input)
    original = capsys.readouterr().out
    assert _BLOCK not in original
    if "agent_id" in host_input:
        assert json.loads(original)["hookSpecificOutput"]["permissionDecision"] == "deny"
    case.send()
    assert _BLOCK in capsys.readouterr().out


def test_failed_state_write_does_not_hold_either_operation(case, capsys, monkeypatch):
    case.turn("correction-1")
    monkeypatch.setattr(completion_correction, "update_state", lambda *args, **kwargs: False)
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    case.deliver("sent")
    case.exit()
    assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"


def test_unreadable_state_does_not_hold_exit(case, capsys):
    case.turn("correction-1")
    case.deliver("sent")
    path = session_state.state_path(_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ broken", encoding="utf-8")
    case.exit()
    assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"
    assert path.read_text(encoding="utf-8") == "{ broken"


@pytest.mark.asyncio
async def test_held_completion_is_not_delivered_and_resolved_retry_gets_receipt(case, capsys, monkeypatch):
    case.turn("correction-1")
    ui = AsyncMock(return_value={"id": "isolated-delivery", "ok": True})
    monkeypatch.setattr(function_hook_requests, "request", ui)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", None)
    monkeypatch.setattr(mcp_tools, "_MANAGER", SimpleNamespace(launcher_session_id=lambda: _SESSION))
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)

    case.send()
    refused = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert refused["permissionDecision"] == "deny"
    assert _BLOCK in refused["permissionDecisionReason"]
    ui.assert_not_awaited()
    assert not case.exit_path.exists()

    case.contract.write_text("## 完遂事項\n\n- 原因を直し、回帰試験を確認した。\n", encoding="utf-8")
    case.send()
    allowed = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert allowed["permissionDecision"] == "allow"
    response = await mcp_tools.mcp.call_tool("send_to_user", allowed.get("updatedInput", _MESSAGE))
    assert isinstance(response, CallToolResult) and response.structured_content is not None
    assert response.structured_content["ok"] is True
    ui.assert_awaited_once()
    assert ui.await_args is not None
    caller, operation, sent = ui.await_args.args
    assert (caller, operation) == (_SESSION, "send_to_user")
    assert sent["kind"] == "completion" and sent["message"].startswith(_MESSAGE["message"])
    case.append(
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": _SEND, "id": "retry", "input": sent}]}},
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "retry", "content": json.dumps(response.structured_content)}]
            },
        },
    )
    case.exit()
    assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"


@pytest.mark.parametrize(
    "example",
    [
        "    分類: 是正",
        "<!--\n分類: 是正\n-->",
        "確認例です。\n<!--\n分類: 是正\n-->",
        "```text\n分類: 是正\n```",
        "> 分類: 是正",
        "<blockquote>\n分類: 是正\n</blockquote>",
        "以下は例です。 <blockquote>\n分類: 是正\n</blockquote>\n分類: 質問",
        "<q>\n分類: 是正\n</q>",
    ],
)
@pytest.mark.parametrize("positive_first", ["send", "exit"])
def test_classification_examples_do_not_consume_hold_at_either_entry(case, capsys, example, positive_first):
    case.turn("correction-1")
    records = case.record.read_text(encoding="utf-8").splitlines()
    case.record.write_text(records[0] + "\n", encoding="utf-8")
    case.append({"type": "assistant", "message": {"content": [{"type": "text", "text": example}]}})
    case.deliver("sent")
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
    case.exit()
    assert _BLOCK not in capsys.readouterr().out
    assert completion_exit.read_state(case.exit_path)["status"] == "requested"
    case.classify("是正")
    case.exit_path.unlink()
    if positive_first == "send":
        case.send()
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
        case.exit()
        assert _BLOCK not in capsys.readouterr().out
        assert case.exit_path.exists()
    else:
        case.exit()
        assert _BLOCK in capsys.readouterr().out and not case.exit_path.exists()
        case.send()
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_reclassification_and_removing_wrong_record_restore_preflight(case, capsys):
    case.turn("correction-1")
    case.send()
    notice = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "誤分類を確認したら" in notice and "「完遂事項」" in notice
    case.classify("質問")
    case.send(tool=_SEND + "_preflight", arguments={"draft": _MESSAGE["message"]})
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedInput"]["ready"] is False
    case.contract.write_text("## 完遂事項\n\n- 分類を確認した。\n", encoding="utf-8")
    case.send(tool=_SEND + "_preflight", arguments={"draft": _MESSAGE["message"]})
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedInput"]["ready"] is True
    case.send()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"


@pytest.mark.parametrize("mode", ["send", "exit"])
def test_html_quote_of_origin_does_not_consume_first_hold(case, capsys, mode):
    line = case.turn("correction-1")
    text = case.correction.read_text(encoding="utf-8")
    prefix, _, origin = text.strip().rpartition("\n")
    case.correction.write_text(f"{prefix}\n<blockquote>\n{origin}\n</blockquote>\n", encoding="utf-8")
    if mode == "send":
        case.send()
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
        case.pending(line)
        case.send()
        assert _BLOCK in capsys.readouterr().out
    else:
        case.deliver("sent")
        case.exit()
        assert _BLOCK not in capsys.readouterr().out
        assert completion_exit.read_state(case.exit_path)["status"] == "requested"
        case.pending(line)
        case.exit()
        assert _BLOCK in capsys.readouterr().out
