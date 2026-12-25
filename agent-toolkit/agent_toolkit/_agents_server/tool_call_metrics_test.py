from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    admission,
    input_validation,
    launch_requests,
    launch_requests_preflight,
    logging_config,
    mcp_transport,
    runner_answers,
    runner_client,
    tool_call_metrics,
)
from agent_toolkit._agents_server.session_errors import CandidatesQuotaExhausted, StartInputError
from agent_toolkit._common import file_lock, process_tree, state_paths
from agent_toolkit._common.agents_server_tools import StartMode
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture
def metrics_path(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    instance = logging_config.ServerInstance("test-instance", logging_config.instance_path("test-instance", tmp_path))
    monkeypatch.setattr(logging_config, "current_server_instance", lambda: instance)
    monkeypatch.setattr(tool_call_metrics, "_LOG", tool_call_metrics._Log())
    return tmp_path / tool_call_metrics.FILE_NAME


def _read(path: pathlib.Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "expected", "mode"),
    [
        ("start", {"mode": "delegate"}, "success", "delegate"),
        ("start", {"mode": "mode-secret"}, "invalid_input", "その他"),
        ("start", {"mode": {"secret": "mode-secret"}}, "invalid_input", "その他"),
        ("start", {"mode": None}, "success", "task"),
        ("start", {}, "success", "task"),
        ("unregistered-secret", {}, "invalid_input", None),
        ("send_message", {"instruction": "instruction-secret"}, "success", None),
        ("send_message", {}, "invalid_input", None),
        ("bad_arguments", {}, "invalid_input", None),
        ("reject", {}, "authorization_denied", None),
        ("cancel", {}, "cancelled", None),
        ("collect_handoff", {}, "waiting", None),
        ("crash", {}, "unexpected_error", None),
        ("exhausted", {}, "quota_exhausted", None),
        ("refused", {}, "full", None),
        ("unclassified", {}, "unexpected_error", None),
    ],
)
async def test_registered_tool_records_only_known_values(
    metrics_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    name: str,
    arguments: dict[str, Any],
    expected: str,
    mode: str | None,
) -> None:
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def start(mode: StartMode | None = None) -> dict[str, Any]:
        return {"status": "running", "response": "response-secret", "mode": mode}

    @server.tool()
    def send_message(instruction: str) -> str:
        return instruction

    @server.tool()
    def bad_arguments() -> None:
        raise ToolError("invalid-input-secret")

    @server.tool()
    def reject() -> None:
        raise PermissionError("authorization-secret")

    entered = asyncio.Event()

    @server.tool()
    async def cancel() -> None:
        entered.set()
        await asyncio.Future()

    @server.tool()
    def collect_handoff() -> dict[str, str]:
        return {"status": "running"}

    @server.tool()
    def crash() -> None:
        raise RuntimeError("looks like invalid_input but is crash-secret")

    @server.tool()
    def exhausted() -> None:
        raise CandidatesQuotaExhausted("no available model candidates: quota-secret", next_action="Wait")

    @server.tool()
    def refused() -> None:
        raise admission.Full(admission.Block("full-secret"))

    @server.tool()
    def unclassified() -> None:
        raise ActionableError("looks like permission denied but is unclassified-secret", next_action="Retry")

    params = CallToolRequestParams(name=name, arguments=arguments)
    if expected == "cancelled":
        task = asyncio.create_task(server._call_registered_tool(None, params))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        response = await server._call_registered_tool(None, params)
        assert isinstance(response, CallToolResult)
        assert response.is_error == (expected not in {"success", "waiting"})
        if expected == "authorization_denied":
            assert response.content[0].type == "text" and "authorization-secret" in response.content[0].text

    start_row, end_row = _read(metrics_path)
    assert start_row["phase"] == "start"
    assert end_row["phase"] == "end"
    assert start_row.get("mode") == mode and "mode" not in end_row
    assert end_row["result"] == expected
    exception_type = {"crash": "RuntimeError", "unclassified": "ActionableError"}.get(name)
    assert end_row.get("exception_type") == exception_type
    warnings = [record.getMessage() for record in caplog.records if "予期しない失敗" in record.getMessage()]
    if exception_type is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert f"tool={name} type={exception_type} reason=" in warning
    assert end_row["elapsed_ms"] >= 0
    assert start_row["tool"] == ("未登録" if name == "unregistered-secret" else name)
    assert start_row["version"]
    assert start_row["call_id"]
    assert start_row["instance_id"] == "test-instance"
    assert start_row["transport"] == "mcp"
    for key in {"tool", "version", "transport", "instance_id", "call_id"}:
        assert start_row[key] == end_row[key]
    for row in (start_row, end_row):
        assert datetime.datetime.fromisoformat(row["timestamp"]).astimezone().isoformat() == row["timestamp"]
    assert "secret" not in metrics_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_failed_append_does_not_change_tool_response(metrics_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")
    events: list[str] = []

    @server.tool()
    def echo() -> str:
        events.append("tool")
        return "response"

    params = CallToolRequestParams(name="echo")
    expected = await server.call_tool("echo", {})
    events.clear()

    def fail(*_args: Any, **_kwargs: Any) -> None:
        events.append("record")
        raise OSError("rotation failed")

    with monkeypatch.context() as patch:
        patch.setattr(file_lock, "rotate_if_needed", fail)
        assert await server._call_registered_tool(None, params) == expected
        assert events == ["record", "tool", "record"]
        assert not metrics_path.exists()
    assert await server._call_registered_tool(None, params) == expected
    start_row, end_row = _read(metrics_path)
    assert start_row["dropped"] == 2
    assert "dropped" not in end_row


@pytest.mark.asyncio
async def test_locked_file_drops_both_rows_without_waiting(metrics_path: pathlib.Path) -> None:
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def echo() -> str:
        return "response"

    lock_path = metrics_path.with_name(metrics_path.name + ".lock")
    code = """
import pathlib
import sys

from agent_toolkit._common.file_lock import acquire_lock

with pathlib.Path(sys.argv[1]).open("a+", encoding="utf-8") as file:
    acquire_lock(file)
    print("locked", flush=True)
    sys.stdin.readline()
"""
    params = CallToolRequestParams(name="echo")

    async def invoke() -> CallToolResult:
        response = await server._call_registered_tool(None, params)
        assert isinstance(response, CallToolResult)
        return response

    with process_tree.process_scope(
        [sys.executable, "-c", code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as owner:
        try:
            assert owner.stdout is not None
            assert await asyncio.to_thread(owner.stdout.readline) == "locked\n"
            actual = await asyncio.to_thread(lambda: asyncio.run(invoke()))
            assert actual == await server.call_tool("echo", {})
            assert owner.poll() is None
            assert not metrics_path.exists()
        finally:
            await asyncio.to_thread(owner.communicate, timeout=10)
            assert owner.returncode == 0
    assert await invoke() == actual
    start_row, end_row = _read(metrics_path)
    assert start_row["dropped"] == 2
    assert "dropped" not in end_row


@pytest.mark.asyncio
async def test_rotation_bounds_two_generations_across_midnight(
    metrics_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def echo() -> str:
        return "response"

    limit = 1024
    monkeypatch.setattr(tool_call_metrics, "_MAX_BYTES", limit)
    clock = datetime.datetime(2026, 11, 30, 23, 59, tzinfo=datetime.UTC)
    monkeypatch.setattr(tool_call_metrics, "_timestamp", lambda: clock.isoformat())
    rotated = metrics_path.with_suffix(".jsonl.1")
    expected = await server.call_tool("echo", {})
    for _ in range(16):
        assert await server._call_registered_tool(None, CallToolRequestParams(name="echo")) == expected
        current = metrics_path.read_bytes().splitlines(keepends=True)
        previous = rotated.read_bytes().splitlines(keepends=True) if rotated.exists() else []
        for lines in (current, previous):
            if lines:
                assert sum(map(len, lines)) <= limit + len(lines[-1])
        clock += datetime.timedelta(seconds=10)
    assert _read(rotated)[0]["timestamp"].startswith("2026-12-01")
    assert _read(metrics_path)[-1]["timestamp"].startswith("2026-12-01")
    assert set(metrics_path.parent.iterdir()) == {
        metrics_path,
        rotated,
        metrics_path.with_name(metrics_path.name + ".lock"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "result"), [("input", "invalid_input"), ("cwd", "unexpected_error")])
async def test_send_message_separates_input_errors(metrics_path, tmp_path, case, result):
    from agent_toolkit._agents_server import launch_requests_materials

    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def send_message() -> None:
        if case == "input":
            launch_requests_materials.material_paths("指摘の扱い", str(tmp_path / "missing.md"))
        raise ActionableError("作業場所がない", next_action="確認する")

    response = await server._call_registered_tool(None, CallToolRequestParams(name="send_message", arguments={}))
    assert isinstance(response, CallToolResult) and response.is_error
    _, end = _read(metrics_path)
    assert end["result"] == result
    assert ("exception_type" in end) == (result == "unexpected_error")


def _worker_refusal(case: str) -> ActionableError:
    if case == "answered_cwd":
        with pytest.raises(ActionableError) as raised:
            launch_requests_preflight.require_working_directory("/missing/directory")
        return raised.value
    if case == "answered_authority":
        return ActionableError(Check.AUTHORITY.explain("枠の外の候補"), next_action="枠の中の候補を選ぶ")
    return ActionableError("担当のプロセスが止まった", next_action="状態を確かめる")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "result"),
    [
        ("full", "full"),
        ("input", "invalid_input"),
        ("role", "invalid_input"),
        ("prompt", "invalid_input"),
        ("answered_cwd", "invalid_input"),
        ("answered_authority", "authorization_denied"),
        ("answered_stop", "unexpected_error"),
        ("crash", "unexpected_error"),
    ],
)
async def test_command_without_server_instance_classifies_and_records_refusals(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str, result: str
) -> None:
    monkeypatch.setattr(logging_config, "current_server_instance", lambda: None)
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def start() -> None:
        if case == "full":
            raise admission.Full(admission.Block("満員"))
        if case == "input":
            raise StartInputError("入力がない", next_action="入力を渡す")
        if case == "role":
            launch_requests.resolve_task_document_path("general")
        if case == "prompt":
            input_validation.validate_prompt(" ")
        if case.startswith("answered_"):
            raise runner_client._raised(runner_answers.error_payload(_worker_refusal(case)))
        raise RuntimeError("想定外")

    response = await server._call_registered_tool(None, CallToolRequestParams(name="start", arguments={}))

    assert isinstance(response, CallToolResult) and response.is_error
    warnings = [record for record in caplog.records if "予期しない失敗" in record.getMessage()]
    assert len(warnings) == (result == "unexpected_error")
    start_row, end_row = _read(state_paths.state_dir() / tool_call_metrics.FILE_NAME)
    assert end_row["result"] == result
    assert start_row["transport"] == end_row["transport"] == "cli"
    assert start_row["instance_id"] == end_row["instance_id"]
