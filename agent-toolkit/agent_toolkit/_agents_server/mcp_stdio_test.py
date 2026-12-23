from __future__ import annotations

import contextlib
import os
import pathlib
import threading
from types import SimpleNamespace
from typing import Any

import anyio
import claude_agent_sdk
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.message import SessionMessage
from mcp.types import CallToolRequestParams, CallToolResult, ErrorData, JSONRPCError, JSONRPCRequest, JSONRPCResponse

from agent_toolkit._agents_server import codex as codex_backend
from agent_toolkit._agents_server import (
    logging_config,
    mcp_tools,
    mcp_transport,
    service_transport,
    session_errors,
)
from agent_toolkit._agents_server import service as agents_service
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_environment as _launcher_environment,
)
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_runtime as _launcher_runtime,
)
from agent_toolkit._common import (
    runtime_environment,
    state_paths,
)
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_registered_tool_processing_exception(monkeypatch: pytest.MonkeyPatch) -> None:

    def fail_list(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("injected processing failure")

    monkeypatch.setattr(mcp_tools._default_manager(), "list_sessions", fail_list)
    result = await mcp_tools.mcp._call_registered_tool(None, CallToolRequestParams(name="list", arguments={}))
    assert isinstance(result, CallToolResult) and result.is_error
    assert any(
        "injected processing failure" in part.text and NEXT_ACTION_PREFIX in part.text
        for part in result.content
        if part.type == "text"
    )


class _FailingSend:
    """id=3の応答だけ送信に失敗する送信先。"""

    async def send(self, item: SessionMessage) -> None:
        if getattr(item.message, "id", None) == 3:
            raise OSError("write failed")

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_initialization_streams_persist_initialize_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """共有管理サービスの接続と同じ組み立てで、initializeの受信、応答完了および失敗を永続ログへ記録する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    logging_config.configure_logging()
    # SDK 2.3.0のJSON-RPC型から、受信と送信の公式構造を生成する。
    sender, receiver = anyio.create_memory_object_stream[SessionMessage | Exception](4)
    for i in range(1, 5):
        sender.send_nowait(SessionMessage(JSONRPCRequest(jsonrpc="2.0", method="initialize", id=i)))
    tracker = mcp_transport._InitializationLogTracker()
    read = mcp_transport._InitializationLoggingReceiveStream(receiver, tracker)
    write = mcp_transport._InitializationLoggingSendStream(_FailingSend(), tracker)
    try:
        async with sender, receiver:
            for i in range(1, 5):
                await read.receive()
                if i == 4:
                    break
                response = (
                    JSONRPCError(jsonrpc="2.0", id=i, error=ErrorData(code=-32602, message="invalid initialize"))
                    if i == 2
                    else JSONRPCResponse(jsonrpc="2.0", id=i, result={})
                )
                with contextlib.suppress(OSError):
                    await write.send(SessionMessage(response))
    finally:
        tracker.transport_closed()
        logging_config.close_logging()

    content = (tmp_path / "agents-server.log").read_text(encoding="utf-8")
    assert "MCP initializeを受信しました: request_id=1" in content
    assert "MCP initialize応答が完了しました: request_id=1" in content
    assert "MCP initialize応答が失敗しました: request_id=2" in content
    assert "exception_type=ErrorData exception=invalid initialize" in content
    assert "MCP initialize応答の送信に失敗しました: request_id=3" in content
    assert "MCP initializeが未完了のままtransportが終了しました: request_id=4" in content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "operation"),
    [
        (ActionableError("理由の本文", next_action="`list`で保持状態を確かめる"), "`list`で保持状態を確かめる"),
        (session_errors.SessionInitializationTimeoutError("initialize timed out"), "atk agents logs"),
        (codex_backend.AppServerError("failed to start codex app-server"), "導入と認証"),
        (RuntimeError("unexpected failure"), "`show`"),
        (ValueError("unexpected value"), "受理形式"),
        (claude_agent_sdk.CLINotFoundError("Claude Code not found"), "導入と認証"),
    ],
    ids=["actionable", "initialization-timeout", "backend-start", "other", "plain-value-error", "claude-sdk-cli-missing"],
)
async def test_tool_error_body_carries_next_action(
    error: Exception,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCPツールのエラー本文は理由の後に`次の操作: `の行を持ち、失敗の種類に応じた操作を示す。

    MCPServerは例外の`str()`をエラー本文へ使うため、共通の例外型の次の操作も想定外の例外の案内も、
    登録の共通層が加えない限り委譲元へ届かない。
    """

    def raise_error(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise error

    async def keep_registry(_session_id: str) -> None:
        return None

    monkeypatch.setattr(
        mcp_tools, "_MANAGER", SimpleNamespace(take_over_orphaned_session=keep_registry, show_session=raise_error)
    )

    with pytest.raises(ToolError) as raised:
        await mcp_tools.mcp.call_tool("show", {"session_id": "3468feae-b2bf-4d67-ac55-3c40207e8b5b"})

    body = str(raised.value)
    reason, next_action = body.split(f"\n{NEXT_ACTION_PREFIX}", 1)
    assert reason.endswith(str(error))
    assert operation in next_action


def test_candidate_unavailable_next_action_follows_its_cause() -> None:
    """候補の不成立が原因に応じた次の操作を持つ場合はその操作を返し、利用上限で認証の確認へ誘導しない。"""
    waiting = "解除予定まで待つか、`model_type`へ別のengineの候補を指定して起動し直す"
    limited = codex_backend.StartCandidateUnavailable("利用上限で通常利用できない", next_action=waiting)
    assert mcp_transport._unexpected_error_next_action(limited) == waiting
    plain = codex_backend.StartCandidateUnavailable("candidateDependencyUnavailable")
    assert "導入と認証" in mcp_transport._unexpected_error_next_action(plain)


@pytest.mark.asyncio
async def test_peer_eof_before_first_request(monkeypatch, tmp_path, caplog):
    from multiprocessing import Pipe

    server, caller = Pipe()
    monkeypatch.setattr(service_transport, "authenticate", lambda *_args, **_kwargs: 123)
    caller.close()
    caplog.set_level("INFO")
    state = agents_service._PeerState()
    unused: Any = None
    await agents_service.serve_peer(server, tmp_path, unused, unused, unused, unused, state, unused)
    assert server.closed and not state.pending
    assert "初回要求前" in caplog.text
    assert "接続が失敗" not in caplog.text


@pytest.mark.asyncio
async def test_initialize_cancel_and_required_send_failure(caplog):
    from mcp.types import JSONRPCNotification

    caplog.set_level("INFO")
    tracker = mcp_transport._InitializationLogTracker()
    for identifier in (1, 3):
        tracker.receive(SessionMessage(JSONRPCRequest(jsonrpc="2.0", method="initialize", id=identifier)))
    tracker.receive(
        SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/cancelled", params={"requestId": 1}))
    )
    output = mcp_transport._InitializationLoggingSendStream(_FailingSend(), tracker)
    with pytest.raises(OSError) as caught:
        await output.send(SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=3, result={})))
    tracker.transport_closed()
    assert "取り消しを受信しました: request_id=1" in caplog.text
    assert "応答の送信に失敗しました: request_id=3" in caplog.text
    assert "未完了" not in caplog.text
    assert tracker.reported(ExceptionGroup("wrapper", [caught.value]))
    assert not tracker.reported(ExceptionGroup("mixed", [caught.value, OSError()]))


@pytest.mark.parametrize("extra", [None, "notifications/initialized", "tools/list", "initialize"])
def test_input_eof_only_discards_locally_answered_initialization(monkeypatch, extra):
    from agent_toolkit._agents_server import service_forward_link

    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    bridge.startup_messages = [(initialize, True)]
    if extra:
        queued = {"jsonrpc": "2.0", "method": extra}
        if extra != "notifications/initialized":
            queued["id"] = 2
        bridge.startup_messages.append((queued, False))
    expected = list(bridge.startup_messages)
    waiting = threading.Event()
    wait_for = bridge.condition.wait_for

    def wait(condition):
        waiting.set()
        return wait_for(condition)

    monkeypatch.setattr(bridge.condition, "wait_for", wait)
    os.close(bridge._stdin)
    bridge._stdin, writer = os.pipe()
    os.close(writer)
    bridge.reader.start()
    try:
        assert waiting.wait()
        with bridge.condition:
            assert bridge.startup_messages == (expected if extra else [])
            assert bridge.input_closed is (extra is None)
            assert bridge.failure is None
    finally:
        bridge.close()
        bridge.reader.join()
    assert not bridge.reader.is_alive()
