"""`_agents_server/tool_descriptions.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import json
import pathlib
import re
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import manager_send, mcp_tools, state, tool_arguments
from agent_toolkit._common.agents_server_tools import LIGHT_ROLES
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
    _start_tool,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_description_selects_mode_and_lists_minimal_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    tool = _start_tool()
    description = tool.description + tool.parameters["properties"]["role"]["description"]
    examples = dict(re.findall(r"^- ([^:]+): `(\{[^`]+\})`", description, re.MULTILINE))
    assert set(examples) == {"通常の委譲", "役割", "レーン", "explore", "write", "shell"}
    contract = tmp_path / "work-contract.md"
    contract.write_text("# 全体作業契約\n", encoding="utf-8")
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, _backend):
        manager_conversation.use(monkeypatch, manager)
        for name, example in examples.items():
            arguments = json.loads(example.replace("{...}", "{}"))
            if name == "write":
                assert "model_override" not in arguments
                assert "model_override_evidence" not in arguments
            arguments["cwd"] = str(tmp_path)
            if "whole_contract_path" in arguments:
                arguments["whole_contract_path"] = str(contract)
            if "params" in arguments:
                arguments.pop("lane", None)
                arguments["role"] = "external-write-review"
                arguments["params"] = _observed_input_params("external-write-review.subagent.md", tmp_path)
            response = await mcp_tools.mcp.call_tool("start", arguments)
            assert isinstance(response, CallToolResult)
            assert response.structured_content is not None
            shown = await manager_conversation.show(manager, response.structured_content["session_id"])
            assert shown["launch_kind"] == ({"通常の委譲": "delegate"}.get(name, name if name in LIGHT_ROLES else "explore"))


@pytest.mark.asyncio
async def test_tool_descriptions_fit_claude_code_truncation_and_describe_every_argument() -> None:
    """Claude Codeが初期送信で切り詰める4,096文字に説明を収め、全引数へ説明を付けて単体で呼び出せるようにする。

    初期送信の上限内なら、ツール検索で後から読む説明の上限16,384文字も満たす。
    出典はClaude Codeのv2.1.295（検索後16,384文字）とv2.1.296（初期送信とinstructions4,096文字）のリリースノート。
    """
    assert len(mcp_tools.mcp.instructions or "") <= 4096
    for tool in await mcp_tools.mcp.list_tools():
        assert len(tool.description or "") <= 4096, tool.name
        for name, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), f"{tool.name}.{name}"


@pytest.mark.asyncio
async def test_tools_show_choices_and_effects() -> None:
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    targets = tools["apply_runtime_changes"].input_schema["properties"]["targets"]
    assert targets["items"]["enum"] == ["plugins", "agents_server"]
    assert tools["send_to_user"].input_schema["properties"]["kind"]["enum"] == ["completion", None]
    # 注釈がない操作は、MCPの既定で破壊的な書き込みと読まれる。 pyfltr: allow-comment
    assert all(tool.annotations is not None for tool in tools.values())
    assert tools["collect_handoff"].annotations is not None and tools["collect_handoff"].annotations.read_only_hint


@pytest.mark.asyncio
async def test_mcp_introductions_distinguish_handoff_from_fresh_start() -> None:
    instructions = (mcp_tools.mcp.instructions or "").splitlines()
    assert any("start(handoff_from=" in line and "依頼" in line and "進捗" in line for line in instructions[1:3])
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    intro = (tools["start"].description or "").splitlines()[1]
    assert '"handoff_from"' in intro and "終了した前任" in intro
    assert "作業場" in intro and "進捗を復元" in intro
    assert all(argument in intro for argument in ("handoff_from", "step", "model_override"))


@pytest.mark.asyncio
async def test_mcp_input_guidance_points_to_the_role_input_command() -> None:
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    example = "atk run-script delegation-prompt -- --kind inputs <役割名>"
    for tool_name, parameter in (("start", "params"), ("send_message", "instruction"), ("send_message", "params")):
        guidance = tools[tool_name].input_schema["properties"][parameter]["description"]
        assert example in guidance


@pytest.mark.asyncio
async def test_draft_review_guidance_example_reaches_assigned_review_on_first_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    description = tools["send_message"].description
    assert description is not None
    assert "`atk run-script delegation-prompt -- --kind inputs <役割名>`" in description
    response_file = tmp_path / "response.md"
    response_file.write_text("指摘1は2節を直し、元の手順で続行できた\n", encoding="utf-8")
    draft = tmp_path / "draft.md"
    request = tmp_path / "request.md"
    for path in (draft, request):
        path.write_text("# 合成の原稿\n", encoding="utf-8")

    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path="wi-draft-review",
            extra_params={
                "要求原本": str(request),
                "確認段階": "本文",
                "原稿": str(draft),
                "引き継ぎ記録先": str(tmp_path / "handoff.md"),
            },
        )
        result = await mcp_tools.mcp.call_tool(
            "send_message",
            {
                "session_id": started["session_id"],
                "instruction": "再判定せよ",
                "extra_params": {"指摘の扱い": str(response_file), "原稿": str(draft)},
            },
        )
        assert isinstance(result, CallToolResult)
        assert result.structured_content is not None
        assert result.structured_content["delivery"] in {"steered", "reply_started"}
        assert backend.send_calls == 1
        assert "再判定せよ" in backend.prompts[-1]
        assert f"指摘の扱い: {response_file}" in backend.prompts[-1]


@pytest.mark.asyncio
async def test_shared_mcp_does_not_designate_a_conversation_delivery_tool() -> None:
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    description = tools["send_to_user"].description
    assert description and "mod" in description
    assert "ユーザーへの発話" not in description
    assert "send_to_user" not in (mcp_tools.mcp.instructions or "")


@pytest.mark.parametrize("operation", ["send_message", "kill"])
@pytest.mark.asyncio
async def test_public_timeout_description_matches_effective_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, operation: str
) -> None:
    """公開操作の省略時に実装が使う待機予算が、schemaと説明の秒数に一致する。"""
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    tool = tools[operation]
    arguments = tool_arguments.SEND if operation == "send_message" else tool_arguments.KILL
    limit = next(item for item in arguments if item.name == "timeout")
    observed: list[float] = []
    real_wait_for = asyncio.wait_for
    real_timeout = asyncio.timeout

    def observe_timeout(seconds: float) -> asyncio.Timeout:
        observed.append(seconds)
        return real_timeout(0.001)

    async def observe_wait_for(awaitable: Any, timeout: float | None, **_kwargs: Any) -> Any:
        assert timeout is not None
        observed.append(timeout)
        return await real_wait_for(awaitable, timeout=0.001)

    # 期限の減算だけを固定し、実際のロック待ちと取消・公開エラーへの変換は動かす。
    proxy = SimpleNamespace(
        **{
            **vars(asyncio),
            "timeout": observe_timeout,
            "wait_for": observe_wait_for,
            "get_running_loop": lambda: SimpleNamespace(time=lambda: 0.0),
        }
    )
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        session = state.SessionState("timeout-contract", str(tmp_path), engine="codex", turn_id="turn")
        manager.sessions[session.session_id] = session
        async with session.turn_control_lock:
            with monkeypatch.context() as scoped:
                scoped.setattr(manager_send if operation == "send_message" else server_manager, "asyncio", proxy)
                with pytest.raises(ToolError, match="timed out"):
                    await mcp_tools.mcp.call_tool(
                        operation,
                        {"session_id": session.session_id, **({"prompt": "追加指示"} if operation == "send_message" else {})},
                    )
        assert backend.send_calls == backend.interrupt_calls == 0
        assert session.session_id in manager.sessions

    assert observed == [limit.default]
    for description in (tool.description or "", limit.text):
        seconds = {float(value) for value in re.findall(r"(\d+(?:\.\d+)?)秒", description)}
        assert observed[0] in seconds, (operation, description, observed)
