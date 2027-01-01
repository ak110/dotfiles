from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import uuid

import psutil
import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import agent_operations, direct, mcp_tools, mcp_worker, tool_commands
from agent_toolkit._atk import child_atk
from agent_toolkit._common import agents_db, connection_limit, runtime_environment, state_paths, subject_write_guard
from agent_toolkit._testing import helpers


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("name", [*sorted(mcp_tools._REMOVED_TOOLS), "permissions"])
async def test_a_removed_tool_runs_nothing_and_names_its_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("消えたツールの呼び出しが処理へ進んだ")

    monkeypatch.setattr(direct.Conversations, "bound", unexpected)
    monkeypatch.setattr(agent_operations, "perform", unexpected)
    tools = mcp_worker.Tools(runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path))
    try:
        result = await tools.call(None, CallToolRequestParams(name=name, arguments={"session_id": "child", "prompt": "続ける"}))
    finally:
        await tools.close()

    assert isinstance(result, CallToolResult) and result.is_error
    [content] = result.content
    assert isinstance(content, TextContent)
    assert "何も実行していません" in content.text
    command = mcp_tools._REMOVED_TOOLS.get(name)
    assert (f"`atk agents {command}`" if command else "UWI") in content.text
    assert not agents_db.exists()


@pytest.mark.asyncio
async def test_every_agent_operation_is_refused_by_name_and_not_listed() -> None:
    assert set(tool_commands.TOOLS.values()) <= mcp_tools._REMOVED_TOOLS.keys()
    assert not {tool.name for tool in await mcp_tools.mcp.list_tools()} & mcp_tools._REMOVED_TOOLS.keys()


@pytest.mark.asyncio
async def test_a_trial_subject_is_kept_from_every_tool_that_is_not_known_to_be_safe() -> None:
    safe = {"send_to_user", "compact_conversation"}
    listed = {tool.name for tool in await mcp_tools.mcp.list_tools()}
    assert listed - safe == set(subject_write_guard.AGENTS_SERVER_OPERATION_TOOLS), (
        "足したツールで担当を動かせるなら`subject_write_guard.AGENTS_SERVER_OPERATION_TOOLS`へ、動かせないならこの試験の`safe`へ足す"
    )


@pytest.mark.asyncio
async def test_atk_agents_passes_each_argument_and_returns_the_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    code = "import os, sys; print(os.getcwd(), sys.argv[1:]); print('理由', file=sys.stderr); sys.exit(3)"
    monkeypatch.setattr(child_atk, "argv", lambda args: [sys.executable, "-X", "utf8", "-c", code, *args])
    arguments = ["start", "空白と'引用符'\n改行"]
    result = await mcp_tools.atk_agents(arguments, str(tmp_path))
    assert result["exit_code"] == 3
    assert result["stdout"].strip() == f"{tmp_path} {['agents', *arguments]}"
    assert result["stderr"].strip() == "理由"


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_atk_agents_keeps_the_subscription_limit_after_the_connection_is_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    code = "import json, os; print(json.dumps(dict(os.environ)))"
    monkeypatch.setattr(child_atk, "argv", lambda _args: [sys.executable, "-X", "utf8", "-c", code])
    given = connection_limit.subscription_only("codex", {})
    thread = str(uuid.uuid4())
    for environment in (given, {}):
        caller = runtime_environment.CallerContext({**os.environ, **environment}, tmp_path)
        conversations = direct.Conversations(caller)
        try:
            async with conversations.bound({"threadId": thread}):
                result = await mcp_tools.atk_agents(["start", "調べる"], str(tmp_path))
        finally:
            await conversations.close()
        received = json.loads(result["stdout"])
        assert {name: received.get(name) for name in given} == given


@pytest.mark.asyncio
async def test_atk_agents_requires_an_existing_absolute_directory(tmp_path: pathlib.Path) -> None:
    for cwd in (".", str(tmp_path / "missing")):
        with pytest.raises(ValueError, match="cwd"):
            await mcp_tools.atk_agents(["list"], cwd)


@pytest.mark.real_host
@pytest.mark.asyncio
async def test_a_cancelled_atk_agents_call_stops_its_command(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    ready = tmp_path / "pid"
    code = (
        "import os, pathlib, time; pathlib.Path('pid.new').write_text(str(os.getpid())); "
        "os.replace('pid.new', 'pid'); time.sleep(60)"
    )
    monkeypatch.setattr(child_atk, "argv", lambda _args: [sys.executable, "-c", code])
    call = asyncio.create_task(mcp_tools.atk_agents(["wait"], str(tmp_path)))
    async with asyncio.timeout(30):
        while (published := helpers.read_published(ready)) is None:
            await asyncio.sleep(0.02)
        process = psutil.Process(int(published))
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.to_thread(process.wait, 20)
