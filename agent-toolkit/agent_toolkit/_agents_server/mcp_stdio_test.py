from __future__ import annotations

import contextlib
import pathlib
from types import SimpleNamespace
from typing import Any

import anyio
import claude_agent_sdk
import pytest
from mcp.shared.message import SessionMessage
from mcp.types import (
    UNSUPPORTED_PROTOCOL_VERSION,
    CallToolRequestParams,
    CallToolResult,
    ErrorData,
    JSONRPCError,
    JSONRPCRequest,
    JSONRPCResponse,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from agent_toolkit._agents_server import (
    agent_operations,
    direct_context,
    logging_config,
    mcp_tools,
    mcp_transport,
    session_errors,
)
from agent_toolkit._agents_server import codex as codex_backend
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_environment as _launcher_environment,
)
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_runtime as _launcher_runtime,
)
from agent_toolkit._common import (
    state_paths,
)
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_registered_tool_processing_exception(monkeypatch: pytest.MonkeyPatch) -> None:

    def fail() -> str:
        raise RuntimeError("injected processing failure")

    monkeypatch.setattr(direct_context, "caller", lambda: SimpleNamespace(launcher_session_id=fail))
    result = await mcp_tools.mcp._call_registered_tool(
        None, CallToolRequestParams(name="send_to_user", arguments={"message": "本文"})
    )
    assert isinstance(result, CallToolResult) and result.is_error
    assert any(
        "injected processing failure" in part.text and NEXT_ACTION_PREFIX in part.text
        for part in result.content
        if part.type == "text"
    )


class _FailingSend:
    async def send(self, item: SessionMessage) -> None:
        if getattr(item.message, "id", None) == 3:
            raise OSError("write failed")

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_initialization_streams_persist_initialize_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    logging_config.configure_logging()
    refused = ErrorData(
        code=UNSUPPORTED_PROTOCOL_VERSION,
        message="the initialize handshake is not accepted",
        data={"supported": list(MODERN_PROTOCOL_VERSIONS), "requested": "2025-06-18"},
    )
    errors = {
        2: ErrorData(code=-32602, message="invalid initialize"),
        5: refused,
        6: refused.model_copy(update={"message": "other version", "data": {"supported": ["2025-06-18"]}}),
    }
    order = (1, 2, 5, 6, 3, 4)
    sender, receiver = anyio.create_memory_object_stream[SessionMessage | Exception](len(order))
    for i in order:
        sender.send_nowait(SessionMessage(JSONRPCRequest(jsonrpc="2.0", method="initialize", id=i)))
    tracker = mcp_transport._InitializationLogTracker()
    read = mcp_transport._InitializationLoggingReceiveStream(receiver, tracker)
    write = mcp_transport._InitializationLoggingSendStream(_FailingSend(), tracker)
    try:
        async with sender, receiver:
            for i in order:
                await read.receive()
                if i == 4:
                    break
                response = (
                    JSONRPCError(jsonrpc="2.0", id=i, error=errors[i])
                    if i in errors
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
    assert "MCP initializeを断りました" in content
    failed = [line for line in content.splitlines() if " ERROR " in line and "応答が失敗" in line]
    assert [("request_id=2 " in line, "request_id=6 " in line) for line in failed] == [(True, False), (False, True)]
    assert "MCP initializeが未完了のままトランスポートが終了しました: request_id=4" in content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "operation"),
    [
        (
            ActionableError("理由の本文", next_action="`atk agents list`で保持状態を確かめる"),
            "`atk agents list`で保持状態を確かめる",
        ),
        (session_errors.SessionInitializationTimeoutError("initialize timed out"), "atk agents logs"),
        (codex_backend.AppServerError("failed to start codex app-server"), "導入と認証"),
        (RuntimeError("unexpected failure"), "`atk agents show <session_id>`"),
        (ValueError("unexpected value"), "受理形式"),
        (claude_agent_sdk.CLINotFoundError("Claude Code not found"), "導入と認証"),
    ],
    ids=["actionable", "initialization-timeout", "backend-start", "other", "plain-value-error", "claude-sdk-cli-missing"],
)
async def test_operation_error_body_carries_next_action(
    error: Exception,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_error(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(direct_context, "current", lambda: SimpleNamespace(kill=raise_error))

    result = await agent_operations.perform("kill", {"session_id": "3468feae-b2bf-4d67-ac55-3c40207e8b5b"})

    assert result.is_error
    reason, next_action = result.text.split(f"\n{NEXT_ACTION_PREFIX}", 1)
    assert reason.endswith(str(error))
    assert operation in next_action


def test_candidate_unavailable_next_action_follows_its_cause() -> None:
    waiting = "解除予定まで待つか、`model_type`へ別のエンジンの候補を指定して起動し直す"
    limited = codex_backend.StartCandidateUnavailable("利用上限で通常利用できない", next_action=waiting)
    assert agent_operations._unexpected_error_next_action(limited) == waiting
    plain = codex_backend.StartCandidateUnavailable("candidateDependencyUnavailable")
    assert "導入と認証" in agent_operations._unexpected_error_next_action(plain)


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
