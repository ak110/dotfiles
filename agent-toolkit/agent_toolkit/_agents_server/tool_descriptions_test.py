from __future__ import annotations

import argparse
import asyncio
import pathlib
import re
import shlex
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    manager_send,
    mcp_tools,
    start_inputs,
    state,
    tool_arguments,
    tool_commands,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import help_text
from agent_toolkit._testing import agent_calls, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _manager_with_fake,
    _recording_candidates,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_start_help_examples_start_the_agents_they_describe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    examples = re.findall(r"^  atk agents start (.+)$", help_text.HELP["atk agents start"]["epilog"], re.MULTILINE)
    parser = argparse.ArgumentParser()
    tool_commands.build_parsers(parser.add_subparsers(dest="agents_subcommand"))
    request = tmp_path / "request.md"
    request.write_text("依頼の全文\n", encoding="utf-8")
    values = {"<依頼のファイル>": str(request), "<WI>": "20261225-101219-837.md", "<OID>": "HEAD"}
    monkeypatch.setattr(start_inputs, "working_directory", lambda _cwd, _lane: str(tmp_path))
    _recording_candidates(monkeypatch)
    kinds = []
    async with _manager_with_fake("codex") as (manager, _backend):
        manager_conversation.use(monkeypatch, manager)
        for example in examples:
            words = shlex.split(re.sub("<[^>]+>", lambda found: values.get(found[0], found[0]), example))
            arguments = tool_commands._load_arguments(parser.parse_args(["start", *words]), "start")
            started = await agent_calls.call("start", arguments)
            kinds.append((await manager_conversation.show(manager, started["session_id"], verbose=True))["launch_kind"])
    assert kinds == ["delegate", "explore", "delegate", "delegate"]


@pytest.mark.asyncio
async def test_tool_descriptions_fit_claude_code_truncation_and_describe_every_argument() -> None:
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
    assert all(tool.annotations is not None for tool in tools.values())


@pytest.mark.asyncio
async def test_draft_review_instruction_reaches_assigned_review_on_first_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    response_file = tmp_path / "response.md"
    response_file.write_text("指摘1は2節を直し、元の手順で続行できた\n", encoding="utf-8")
    draft = tmp_path / "draft.md"
    request = tmp_path / "request.md"
    for path in (draft, request):
        path.write_text("# 合成の原稿\n", encoding="utf-8")

    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(
            str(tmp_path),
            subagent_md_path="wi-draft-review",
            extra_params={
                "要求の全文": str(request),
                "確認段階": "本文",
                "原稿": str(draft),
                "引き継ぎ記録先": str(tmp_path / "handoff.md"),
            },
        )
        result = await agent_calls.call(
            "send_message",
            {
                "session_id": started["session_id"],
                "instruction": "再判定せよ",
                "extra_params": {"指摘の扱い": str(response_file), "原稿": str(draft)},
            },
        )
        assert result["delivery"] in {"steered", "reply_started"}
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
async def test_timeout_help_matches_effective_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, operation: str
) -> None:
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
                with pytest.raises(agent_calls.Refused, match="timed out"):
                    await agent_calls.call(
                        operation,
                        {"session_id": session.session_id, **({"prompt": "追加指示"} if operation == "send_message" else {})},
                    )
        assert backend.send_calls == backend.interrupt_calls == 0
        assert session.session_id in manager.sessions

    assert observed == [limit.default]
    seconds = {float(value) for value in re.findall(r"(\d+(?:\.\d+)?)秒", limit.text)}
    assert observed[0] in seconds, (operation, limit.text, observed)
