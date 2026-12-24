"""`start`・`send_message`の引数の定義と、省略した値の補完を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from agent_toolkit._agents_server import launch_requests, mcp_tools, start_inputs, tool_commands
from agent_toolkit._atk import lane_records
from agent_toolkit._common import agents_server_tools, runtime_environment, task_documents
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.launch_requests_support import TaskManager

_ROLES = sorted(
    path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    for path in task_documents.role_document_directory(launch_requests.plugin_root.SERVER_PLUGIN_ROOT).glob("*.subagent.md")
)


@pytest.fixture(name="launched")
def _launched(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    start = AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"})
    manager_conversation.use(monkeypatch, TaskManager(start=start))
    return start


async def _start(**arguments: Any) -> dict[str, Any]:
    result = await mcp_tools.mcp.call_tool("start", arguments)
    assert isinstance(result, CallToolResult) and isinstance(result.structured_content, dict)
    return result.structured_content


def _command_arguments(command: str, *argv: str) -> dict[str, Any]:
    """`atk agents`の引数から、ツールへ渡す引数を作る。  pyfltr: allow-comment"""
    parser = argparse.ArgumentParser()
    tool_commands.build_parsers(parser.add_subparsers(dest="agents_subcommand"))
    return tool_commands._load_arguments(parser.parse_args([command, *argv]), tool_commands.TOOLS[command])


def _ui_review(tmp_path: pathlib.Path, screens: Any, number: Any) -> dict[str, Any]:
    policy = tmp_path / "screen-policy.md"
    policy.write_text("## ユーザー像\n", encoding="utf-8")
    return {
        "対象worktree": str(tmp_path),
        "対象HEAD": "b" * 40,
        "変更画面": screens,
        "同種の既存画面": "なし",
        "主要シナリオ": "操作",
        "ユーザー像": str(policy),
        "検証環境": "Linux",
        "round": number,
    }


@pytest.mark.parametrize("names", [("role", "params"), ("subagent_md_path", "extra_params")], ids=["current", "former"])
@pytest.mark.asyncio
async def test_named_inputs_of_any_json_type_start_the_screen_review(
    launched: AsyncMock, tmp_path: pathlib.Path, names: tuple[str, str]
) -> None:
    """2026-12-24、起動資料どおりの配列の`変更画面`と数値の`round`が、4時間で7回断られた。  pyfltr: allow-comment"""
    bodies = []
    for screens, number in ((["設定画面", "一覧"], 1), ('["設定画面", "一覧"]', "1")):
        await _start(cwd=str(tmp_path), **{names[0]: "ui-ux-review", names[1]: _ui_review(tmp_path, screens, number)})
        bodies.append(launched.await_args_list[-1].kwargs["startup_inputs"] | {"引き継ぎ記録先": ""})
    assert bodies[0] == bodies[1]
    assert bodies[0]["変更画面"] == '["設定画面", "一覧"]' and bodies[0]["round"] == "1"


@pytest.mark.asyncio
async def test_null_input_is_reported_as_missing(launched: AsyncMock, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ToolError, match="必須入力が欠けています: round"):
        await _start(cwd=str(tmp_path), role="ui-ux-review", params=_ui_review(tmp_path, ["設定画面"], None))
    launched.assert_not_awaited()


def test_command_line_and_mcp_give_the_same_arguments() -> None:
    written = _command_arguments(
        "start", "依頼", "--role", "ui-ux-review", "--param", "変更画面=設定画面", "--param", "変更画面=一覧",
        "--param", "round=1", "--step", "review", "-C", "/work", "--lane", "lane-03",
    )  # fmt: skip
    called = {
        "prompt": "依頼",
        "role": "ui-ux-review",
        "params": {"変更画面": ["設定画面", "一覧"], "round": 1},
        "step": "review",
        "cwd": "/work",
        "lane": "lane-03",
    }
    assert agents_server_tools.canonical_arguments(written) == agents_server_tools.canonical_arguments(called)
    submitted = _command_arguments("start-submit", "id", "依頼", "--role", "explore")
    assert submitted == {"request_id": "id", "arguments": {"prompt": "依頼", "role": "explore"}}


@pytest.mark.parametrize("command", ["start", "send-message", "kill", "stop"])
def test_every_public_argument_is_available_in_both_entrances(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    arguments = tool_commands._ARGUMENTS[tool_commands.TOOLS[command]]
    tool = mcp_tools.mcp._tool_manager.get_tool(tool_commands.TOOLS[command])
    assert tool is not None
    shown = [item for item in arguments if not item.hidden]
    assert tool.parameters["properties"].keys() == {item.name for item in shown}
    parser = argparse.ArgumentParser()
    tool_commands.build_parsers(parser.add_subparsers())
    with pytest.raises(SystemExit):
        parser.parse_args([command, "--help"])
    text = capsys.readouterr().out
    assert all((item.flags or (item.metavar or item.name.upper(),))[-1] in text for item in shown)
    options = {word.strip("[],") for word in text.split()}
    assert options.isdisjoint(flag for item in arguments if item.hidden for flag in item.flags)


@pytest.mark.parametrize(
    ("former", "current"),
    [
        ({"mode": "delegate", "prompt": "直す", "model_type": "execute"}, {"prompt": "直す", "step": "execute"}),
        (
            {"mode": "explore", "prompt": "調べる", "model_type": "review"},
            {"role": "explore", "prompt": "調べる", "step": "review"},
        ),
        ({"mode": "shell", "command": "make test", "summary_policy": "結果"}, {"role": "shell", "prompt": "make test"}),
        (
            {"mode": "task", "subagent_md_path": "external-write-review", "extra_params": {"文面ファイル": "@body"}},
            {"role": "external-write-review", "params": {"文面ファイル": "@body"}},
        ),
    ],
    ids=["delegate", "explore", "shell", "task"],
)  # fmt: skip
@pytest.mark.asyncio
async def test_former_arguments_start_the_same_agent(
    launched: AsyncMock, tmp_path: pathlib.Path, former: dict[str, Any], current: dict[str, Any]
) -> None:
    """更新の前から動く担当は、以前の引数で起動を頼む。  pyfltr: allow-comment"""
    body = tmp_path / "body.md"
    body.write_text("文面", encoding="utf-8")
    calls = []
    for arguments in (former, current):
        text = json.dumps(arguments).replace("@body", str(body))
        extra = {"prompt": "補足"} if arguments.get("role", "").startswith("external") else {}
        if "subagent_md_path" in arguments:
            extra = {"prompt": "補足"}
        await _start(cwd=str(tmp_path), **json.loads(text), **extra)
        call = launched.await_args_list[-1]
        calls.append((call.args[0], call.kwargs["launch_kind"], call.args[1].splitlines()[0]))
    assert calls[0] == calls[1]


@pytest.mark.parametrize("role", _ROLES)
@pytest.mark.asyncio
async def test_every_role_starts_from_the_request_alone(launched: AsyncMock, tmp_path: pathlib.Path, role: str) -> None:
    """役割の入力の名前を知らない呼び出しも、本文だけで1回で始まる。  pyfltr: allow-comment"""
    response = await _start(cwd=str(tmp_path), role=role, prompt="この変更を確かめて、結果を1行で返す")
    assert response["session_id"] == "session"
    assert "この変更を確かめて、結果を1行で返す" in launched.await_args_list[-1].args[1]


@pytest.mark.asyncio
async def test_omitted_values_are_filled_and_shown(launched: AsyncMock, tmp_path: pathlib.Path) -> None:
    with runtime_environment.bind(runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)):
        response = await _start(prompt="直す")
        assert response["defaults"] == {"cwd": str(tmp_path), "step": "execute"}
        assert (await _start(prompt="直す", cwd="sub", step="chores"))["defaults"] == {"cwd": str(tmp_path / "sub")}
    assert launched.await_args_list[0].args[2] == str(tmp_path)


def test_lane_selects_the_worktree_of_the_callers_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        {"record": {"lane": "lane-03", "worktree": str(tmp_path / name / "lane-03"), "repo": str(tmp_path / name)}}
        for name in ("one", "two")
    ]
    monkeypatch.setattr(lane_records, "list_resources", lambda: {"records": records})
    monkeypatch.setattr(lane_records, "recovered", lambda _record: False)
    with runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path / "two" / "src")):
        assert start_inputs.working_directory(None, "lane-03") == str(tmp_path / "two" / "lane-03")
        with pytest.raises(ValueError, match="レーンlane-09の作業ツリーが見つからない"):
            start_inputs.working_directory(None, "lane-09")
    with (
        runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path)),
        pytest.raises(ValueError, match="複数ある") as raised,
    ):
        start_inputs.working_directory(None, "lane-03")
    assert str(tmp_path / "one" / "lane-03") in str(raised.value)
