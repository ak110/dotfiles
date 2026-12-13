"""正常拒否と、引用を保った質問・計画の再発行を検証する。"""

# 対象tool集合の追加漏れと内部出力の分離を契約として検証する。
# pylint: disable=protected-access

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import completion_exit, function_hook_requests
from agent_toolkit._common.send_to_user import DELIVERED_NEXT_ACTION
from agent_toolkit._hooks import agents_server_session_advisor
from agent_toolkit._hooks.pretooluse import dispatch, user_facing_checks


def _input(tool: str, text: str) -> dict:
    if tool == "ExitPlanMode":
        return {"plan": text}
    if tool == "AskUserQuestion":
        return {"questions": [{"question": f"確認区分: 選好: 対象範囲\n{text}", "header": "確認", "options": []}]}
    raise AssertionError(f"言語判定対象の入力と回復試験を追加せよ: {tool}")


@pytest.mark.parametrize("tool", sorted(user_facing_checks.USER_FACING_TEXT_TOOL_NAMES))
def test_language_warns_without_resend(tool: str, capsys) -> None:
    payload = {
        "session_id": "language-warning",
        "agent_id": "one",
        "tool_name": tool,
        "tool_input": _input(tool, "The plan needs your approval."),
    }
    assert dispatch.main(json.dumps(payload)) == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output.get("permissionDecision") != "deny"
    assert "日本語の説明として判定できない" in output["additionalContext"]

    assert dispatch.main(json.dumps(payload)) == 0
    assert not capsys.readouterr().out


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("pending", ["未回収の担当: child", None])
async def test_preflight_returns_readiness_without_blocking(monkeypatch, capsys, pending):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: pending)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)
    payload = {
        "session_id": "preflight-readiness",
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_to_user_preflight",
        "tool_input": {"checked": True, "ready": True},
    }
    assert dispatch.main(json.dumps(payload)) == 0
    specific = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "allow"
    assert ("未回収の担当: child" in specific.get("additionalContext", "")) is (pending is not None)
    response = await mcp_tools.mcp.call_tool("send_to_user_preflight", specific["updatedInput"])
    assert isinstance(response, CallToolResult)
    assert response.structured_content == {"ready": pending is None}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "remind"),
    [
        ("## 作業完了報告\n\n### 変えずに残したもの\n\n- 削除条件の成立は未確認。", True),
        ("## 作業完了報告\n\n### 見送り\n\n- 実測では旧環境が参照するため残した。", False),
        ("## 作業完了報告\n\n### 見送り\n\n- 転送の拒否は実測すれば判定できるので変えずに残した。", True),
        ("## 作業完了報告\n\n### 見送り\n\n- 現物で確認し削除条件に該当しないため残した。当初の未確認は解消済み。", False),
        ("## 作業完了報告\n\n### 見送り\n\n- 実機の入力がなく未確認。公開後に再開する。", False),
        ("## 作業完了報告\n\n### 次の工程\n\n- 公開後の結果は未確認。", False),
        ("## 完了報告\n\n依頼を保存した。\n\n### 見送り\n\n- 現物での確認は未確認。", True),
        ("## 作業完了報告\n\n```markdown\n### 見送り\n\n- 未確認。\n```", False),
    ],
)
async def test_preflight_rechecks_retained_items_before_sending(monkeypatch, capsys, report, remind):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: None)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)
    payload = {
        "session_id": "preflight-retained-items",
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_to_user_preflight",
        "tool_input": {"draft": report},
    }
    assert dispatch.main(json.dumps(payload)) == 0
    specific = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "allow"
    guidance = specific.get("additionalContext", "")
    assert ("見送りに再確認が必要な候補が1件" in guidance) == remind
    assert ("現物を確かめ" in guidance) == remind
    response = await mcp_tools.mcp.call_tool("send_to_user_preflight", specific["updatedInput"])
    assert isinstance(response, CallToolResult)
    assert response.structured_content == {"ready": not remind}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("call_prefix", ["toolu", "repl"])
@pytest.mark.parametrize("kind", [None, "completion"])
async def test_saved_report_uses_one_validated_snapshot(monkeypatch, tmp_path, capsys, call_prefix, kind):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    session = "report-owner"
    reference = "rejected-send-to-user-abcd1234"
    root = managed_temp.resolve_session_temp(session)
    saved = root / reference / "message.md"
    saved.parent.mkdir()
    visible = "検査した長文を一度だけ表示する。\n" * 100
    saved.write_bytes(visible.encode("utf-8"))
    monkeypatch.setattr(mcp_tools, "_MANAGER", SimpleNamespace(launcher_session_id=lambda: session))
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", None)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)
    delivery_id = "4" * 32
    confirmed = {"ok": True, "id": delivery_id}
    request = AsyncMock(return_value=confirmed.copy())
    monkeypatch.setattr(function_hook_requests, "request", request)

    def hook(arguments: dict, *, identifier: str = session) -> dict:
        payload = {
            "session_id": identifier,
            "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
            "tool_use_id": f"{call_prefix}_report",
            "tool_input": arguments,
            "cwd": str(tmp_path),
        }
        assert dispatch.main(json.dumps(payload)) == 0
        return json.loads(capsys.readouterr().out)["hookSpecificOutput"]

    with pytest.raises(ToolError, match="事前検査"):
        await mcp_tools.mcp.call_tool("send_to_user", {"body_ref": reference})
    for invalid in ({}, {"body_ref": reference, "message": visible}):
        with pytest.raises(ToolError, match="一方だけ"):
            await mcp_tools.mcp.call_tool("send_to_user", invalid)
    with pytest.raises(ToolError, match="証明できない"):
        await mcp_tools.mcp.call_tool("send_to_user_preflight", {})
    assert hook({"body_ref": reference}, identifier="other")["permissionDecision"] == "deny"
    for misplaced in (str(saved), "../" + reference, "%2e%2e/" + reference):
        assert hook({"body_ref": misplaced})["permissionDecision"] == "deny"
    alias = root / "rejected-send-to-user-abcd1235" / "message.md"
    alias.parent.mkdir()
    os.link(saved, alias)
    assert hook({"body_ref": alias.parent.name})["permissionDecision"] == "deny"
    alias.unlink()
    request.assert_not_awaited()
    original = {"body_ref": reference, **({"kind": kind} if kind is not None else {})}
    ready = hook(original)
    assert ready["permissionDecision"] == "allow"
    saved.write_text("検査後に変えた別の本文。", encoding="utf-8")
    response = await mcp_tools.mcp.call_tool("send_to_user", ready["updatedInput"])
    expected = visible
    inputs = {"message": visible}
    if kind is not None:
        expected = visible.rstrip() + "\n\n以上で、このセッションの作業は全て終わった。"
        inputs = {"message": expected, "kind": kind}
    request.assert_awaited_once_with(session, "send_to_user", inputs)
    assert isinstance(response, CallToolResult)
    assert response.structured_content == {**confirmed, "next_action": DELIVERED_NEXT_ACTION}
    if kind is None:
        return

    call = f"{call_prefix}_report"
    entries = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": call, "name": mcp_tools.CLAUDE_TOOL_NAME, "input": original},
                ],
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": json.dumps(confirmed)}]},
        },
    ]
    record = tmp_path / "projects" / "report" / f"{session}.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    state = {"status": "exiting", "session": session, "call": call}
    assert not completion_exit.save_receipt(session, delivery_id, "後からコピーを書き替える。", root=tmp_path)
    assert completion_exit.report_text(state, root=tmp_path) == expected
    assert not completion_exit.current_reports(entries, session="other")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["completion", None])
async def test_decision_request_rejected_before_display(monkeypatch, tmp_path, capsys, kind):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    request = AsyncMock(return_value={"ok": True, "id": "a" * 32})
    monkeypatch.setattr(function_hook_requests, "request", request)
    monkeypatch.setattr(mcp_tools, "_MANAGER", SimpleNamespace(launcher_session_id=lambda: "report-main"))
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", None)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)
    message = (
        "**あなたに判断してほしいこと**: process-loopの処理量の目標（3時間に60件）は、不具合を直すWIも1件に数えている。"
        "そのため、不具合が増えるほど目標に近づいて見える。目標を「要望の件数」で数える形に変えるか、"
        "本来の必要量（週100件ほど）に合わせて決め直すことを提案する。目標はあなたが決めたものなので、私からは変えていない。"
    )
    with pytest.raises(ToolError, match="採用済みWI") as rejection:
        await mcp_tools.mcp.call_tool("send_to_user", {"message": message, "kind": kind})
    request.assert_not_awaited()
    root = managed_temp.resolve_session_temp("report-main")
    (saved,) = root.glob("rejected-send-to-user-*/message.md")
    assert saved.parent.name in str(rejection.value)
    assert saved.read_text(encoding="utf-8") == message
    saved.write_text("採用済みの判断を適用しました。", encoding="utf-8")
    payload = {
        "session_id": "report-main",
        "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
        "tool_use_id": "toolu_report",
        "tool_input": {"body_ref": saved.parent.name, "kind": kind},
        "cwd": str(tmp_path),
    }
    assert dispatch.main(json.dumps(payload)) == 0
    ready = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert ready["permissionDecision"] == "allow"
    assert ready["updatedInput"]["message"] == saved.read_text(encoding="utf-8")
    await mcp_tools.mcp.call_tool("send_to_user", ready["updatedInput"])
    request.assert_awaited_once()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["気付いた改善点: ", "気付いた改善点:\n- "])
async def test_preflight_warns_before_the_first_delivery(monkeypatch, capsys, prefix):
    monkeypatch.setattr(agents_server_session_advisor, "outstanding_before_completion", lambda *_: None)
    monkeypatch.setattr(mcp_tools, "_UI_DELEGATED", False)
    session = "report-improvement"
    monkeypatch.setattr(mcp_tools, "_MANAGER", SimpleNamespace(launcher_session_id=lambda: session))
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", None)
    request = AsyncMock(return_value={"ok": True, "id": "4" * 32})
    monkeypatch.setattr(function_hook_requests, "request", request)
    draft = prefix + "毎回の手戻り"
    corrected = "気付いた改善点: 毎回の手戻り AWI化ステータス: 修正"
    quoted = "> " + draft.replace("\n", "\n> ")
    for text, missing in ((draft, True), (corrected, False), (quoted, False), (f"```\n{draft}\n```", False)):
        payload = {
            "session_id": session,
            "tool_name": "mcp__plugin_agent-toolkit_agents_server__send_to_user_preflight",
            "tool_input": {"draft": text},
        }
        assert dispatch.main(json.dumps(payload)) == 0
        specific = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert specific["permissionDecision"] == "allow"
        assert ("次の改善点に" in specific.get("additionalContext", "")) is missing
        await mcp_tools.mcp.call_tool("send_to_user_preflight", specific["updatedInput"])
        request.assert_not_awaited()
    await mcp_tools.mcp.call_tool("send_to_user", {"message": corrected})
    request.assert_awaited_once_with(session, "send_to_user", {"message": corrected})
