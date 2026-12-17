"""作業契約に残る未処理の是正を、完了報告の事前確認・本送信・Stopの各検査が示すことを確かめる。 pyfltr: allow-comment"""

import json

import pytest
from mcp.types import CallToolResult

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk import managed_temp
from agent_toolkit._hooks import agents_server_session_advisor, completion_report_gate, work_contract
from agent_toolkit._hooks.pretooluse import dispatch

_SESSION = "completion-unresolved-correction"
_PREFLIGHT = "mcp__plugin_agent-toolkit_agents_server__send_to_user_preflight"
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_CORRECTION = "- 未処理の是正: 完了報告の書式の再発防止（/tmp/record.md）"
_REPORT = "## 作業完了報告\n\n成果を反映した。"


def _contract(completion: str, *, extra: str = "") -> str:
    return (
        f"# 作業契約\n\n## 目的\n\nWIを登録する。\n\n## 完遂事項\n\n{completion}\n\n## 守る制約\n\n- 本文は変えない。\n{extra}"
    )


def _write(text: str) -> None:
    path = managed_temp.resolve_session_temp(_SESSION) / work_contract.RECORD_NAME
    path.write_text(text, encoding="utf-8")


def _hook(capsys: pytest.CaptureFixture[str], tool: str, arguments: dict, tool_use_id: str) -> dict:
    payload = {"session_id": _SESSION, "tool_name": tool, "tool_use_id": tool_use_id, "tool_input": arguments}
    assert dispatch.main(json.dumps(payload)) == 0
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: None)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)


@pytest.mark.parametrize(
    ("completion", "found"),
    [
        (_CORRECTION, True),
        (f"- 登録したWIを報告する\n  {_CORRECTION}", True),
        ("- 未処理の是正：全角の区切り（/tmp/record.md）", True),
        ("- 登録したWIを報告する", False),
        ("- 是正は処理済み", False),
        (f"```markdown\n{_CORRECTION}\n```", False),
    ],
)
def test_unresolved_corrections_reads_completion_section(completion, found):
    _write(_contract(completion))
    assert bool(completion_report_gate.unresolved_corrections(_SESSION)) is found


def test_unresolved_corrections_ignores_other_sections():
    _write(_contract("- 登録したWIを報告する", extra=f"\n## 備考\n\n{_CORRECTION}\n"))
    assert completion_report_gate.unresolved_corrections(_SESSION) == []


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ("- 未解決の認識確認: 配分の節", "配分の節"),
        ("- 統合先への統合と動作の確認", None),
        ("- 未検証: 公開入口", "未検証"),
    ],
)
def test_pending_understanding(row, expected):
    _write(_contract(row))
    notice = completion_report_gate.completion_prerequisite({"session_id": _SESSION}, _SESSION) or ""
    assert ("未解決の認識確認" in notice) == (expected == "配分の節")
    if expected:
        assert expected in notice


def test_no_contract_means_no_correction():
    assert completion_report_gate.unresolved_corrections(_SESSION) == []


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_preflight_holds_until_correction_line_is_removed(capsys):
    _write(_contract(f"- 登録したWIを報告する\n{_CORRECTION}"))
    # 事前確認は試すたびに未送信を返す。同じ文面の再配送は共通の重複抑止で省く。 pyfltr: allow-comment
    for attempt in range(2):
        specific = _hook(capsys, _PREFLIGHT, {"draft": _REPORT}, f"preflight-{attempt}")
        assert specific["permissionDecision"] == "allow"
        if attempt == 0:
            assert "未処理の是正が1件残っている" in specific["additionalContext"]
            assert "完了報告の書式の再発防止" in specific["additionalContext"]
        response = await mcp_tools.mcp.call_tool("send_to_user_preflight", specific["updatedInput"])
        assert isinstance(response, CallToolResult)
        assert response.structured_content == {"ready": False}

    # 是正を終えて行を消した後は、事前確認が通り、本送信にも警告が付かない。 pyfltr: allow-comment
    _write(_contract("- 登録したWIを報告する"))
    specific = _hook(capsys, _PREFLIGHT, {"draft": _REPORT}, "preflight-after")
    assert "未処理の是正" not in specific.get("additionalContext", "")
    response = await mcp_tools.mcp.call_tool("send_to_user_preflight", specific["updatedInput"])
    assert isinstance(response, CallToolResult)
    assert response.structured_content == {"ready": True}
    sent = _hook(capsys, _SEND, {"message": _REPORT, "kind": "completion"}, "send-after")
    assert sent.get("permissionDecision") != "deny"
    assert "未処理の是正" not in sent.get("additionalContext", "")


def test_send_warns_without_blocking(capsys):
    _write(_contract(_CORRECTION))
    sent = _hook(capsys, _SEND, {"message": _REPORT, "kind": "completion"}, "send-early")
    assert sent.get("permissionDecision") != "deny"
    assert "未処理の是正が1件残っている" in sent["additionalContext"]


def test_stop_continues_correction_in_plain_completion():
    _write(_contract(_CORRECTION))
    body = f"{_REPORT}\n\n以上で、このセッションの作業は全て終わった。"
    decision, reason = completion_report_gate.evaluate(json.dumps({"session_id": _SESSION, "last_assistant_message": body}))
    assert decision == "block"
    assert "未処理の是正が1件残っている" in reason


def _tool_entry(name: str, tool_input: dict) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": name, "input": tool_input}]}}


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([_tool_entry("mcp__plugin_agent-toolkit_agents_server__compact_conversation", {"resume": True})], "approve"),
        (
            [
                _tool_entry(
                    "REPL", {"code": 'tools["mcp__plugin_agent-toolkit_agents_server__compact_conversation"](resume=True)'}
                )
            ],
            "approve",
        ),
        (
            [
                _tool_entry("mcp__plugin_agent-toolkit_agents_server__compact_conversation", {}),
                _tool_entry("Bash", {"command": "echo ok"}),
            ],
            "approve",
        ),
        ([_tool_entry("Grep", {"pattern": "mcp__plugin_agent-toolkit_agents_server__compact_conversation"})], "block"),
        (
            [
                _tool_entry("mcp__plugin_agent-toolkit_agents_server__compact_conversation", {}),
                {"type": "user", "message": {"content": "次の依頼"}},
            ],
            "block",
        ),
        (
            [
                _tool_entry("mcp__plugin_agent-toolkit_agents_server__compact_conversation", {}),
                {"type": "system", "subtype": "compact_boundary"},
            ],
            "block",
        ),
    ],
    ids=["mcp-direct", "repl-call", "followed-by-tool", "name-in-grep", "previous-turn", "after-compact"],
)
def test_compaction_reservation_controls_stop_gate(tmp_path, entries, expected):
    _write(_contract(_CORRECTION))
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(item) + "\n" for item in entries), encoding="utf-8")
    payload = json.dumps(
        {
            "session_id": _SESSION,
            "transcript_path": str(transcript),
            "last_assistant_message": "会話を圧縮して続けます。",
        }
    )
    decision, _ = completion_report_gate.evaluate(payload)
    assert decision == expected
