import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from pytools import codex_launcher
from pytools._internal import codex_bridge, codex_recovery, codex_transport


def test_daemon_generation_retries_until_deadline_and_resets_after_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path, timeout=5)
    record = '{"pid":42,"processStartTime":"start"}'
    reads = Mock(side_effect=[PermissionError(), "{", record, "", PermissionError(), "{"])
    monkeypatch.setattr(pathlib.Path, "read_text", reads)
    monkeypatch.setattr(codex_bridge, "time", Mock(monotonic=Mock(side_effect=[0, 3, 6, 9, 11])))

    assert bridge.daemon_generation() is None
    assert bridge.daemon_generation() is None
    assert bridge.daemon_generation() == (42, '"start"')
    assert bridge.daemon_generation() is None
    assert bridge.daemon_generation() is None
    with pytest.raises(json.JSONDecodeError):
        bridge.daemon_generation()


@pytest.mark.parametrize(
    ("event", "continues"),
    [
        ("none", True),
        ("server-started", True),
        ("server-completed", True),
        ("turn/start", False),
        ("turn/interrupt", False),
        ("thread/unsubscribe", False),
    ],
)
@pytest.mark.asyncio
async def test_recovery_rechecks_user_revision_and_interruption(tmp_path: pathlib.Path, event: str, continues: bool) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    bridge.state.observe_client({"method": "initialize", "params": {"clientInfo": {"name": "test"}}})
    bridge.state.observe_client({"id": 1, "method": "thread/start", "params": {}})
    bridge.state.observe_server(
        {
            "id": 1,
            "result": {
                "thread": {"id": "thread", "cwd": "/work"},
                "approvalPolicy": "never",
                "sandbox": {"type": "dangerFullAccess"},
            },
        }
    )
    bridge.state.observe_server({"method": "turn/started", "params": {"threadId": "thread", "turn": {"id": "original"}}})
    sent: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = []
    phases: list[codex_bridge.RecoveryPhase] = []

    async def send(message: dict[str, Any], **_kwargs: Any) -> None:
        sent.append(message)
        phases.append(bridge.phase)
        method = message["method"]
        if method == "initialized":
            return
        result: dict[str, Any] = {}
        if method == "thread/resume":
            result = {"thread": {"id": "thread", "cwd": "/work", "status": {"type": "idle"}}}
        elif method == "thread/turns/list":
            result = {"data": [{"id": "original", "status": "inProgress"}]}
        elif method == "mcpServerStatus/list":
            result = {"data": []}
            if event.startswith("server-"):
                bridge.state.observe_server(
                    {
                        "method": "turn/started" if event == "server-started" else "turn/completed",
                        "params": {
                            "threadId": "thread",
                            "turn": {"id": "resumed" if event == "server-started" else "original"},
                        },
                    }
                )
            elif event != "none":
                bridge._from_client({"method": event, "params": {"threadId": "thread"}})
        responses.append({"id": message["id"], "result": result})

    async def receive(**_kwargs: Any) -> dict[str, Any]:
        return responses.pop(0)

    front = Mock(spec=codex_transport.RpcChannel)
    back = Mock(spec=codex_transport.RpcChannel)
    front.send = AsyncMock()
    back.send = AsyncMock(side_effect=send)
    back.receive = AsyncMock(side_effect=receive)

    await bridge._recover(front, back)
    assert [message["method"] for message in sent] == [
        "initialize",
        "initialized",
        "thread/resume",
        "thread/turns/list",
        "mcpServerStatus/list",
        *(["turn/start"] if continues else []),
    ]
    assert phases == [
        codex_bridge.RecoveryPhase.INITIALIZING,
        codex_bridge.RecoveryPhase.INITIALIZING,
        codex_bridge.RecoveryPhase.RESUMING,
        codex_bridge.RecoveryPhase.RESUMING,
        codex_bridge.RecoveryPhase.RECONNECTING_MCP,
        *([codex_bridge.RecoveryPhase.CHECKING_CONTINUATION] if continues else []),
    ]
    if event in {"turn/interrupt", "thread/unsubscribe"}:
        assert isinstance(bridge.state.conversation, codex_recovery.InterruptedConversation)
    assert bridge.recovery_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "connected", "authenticationRequired"])
async def test_mcp_rpc_failure_reloads_only_a_failed_connection(tmp_path: pathlib.Path, status: str) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    bridge.state.observe_client({"id": 1, "method": "thread/start", "params": {}})
    bridge.state.observe_server(
        {
            "id": 1,
            "result": {
                "thread": {"id": "thread", "cwd": str(tmp_path)},
                "approvalPolicy": "never",
                "sandbox": {"type": "dangerFullAccess"},
            },
        }
    )
    front = Mock(spec=codex_transport.RpcChannel)
    back = Mock(spec=codex_transport.RpcChannel)
    request = AsyncMock(
        side_effect=[
            {"data": [{"name": "probe", "runtimeStatus": status, "tools": {"ping": {}}}]},
            {},
            {"data": [{"name": "probe", "runtimeStatus": "connected"}]},
        ]
    )
    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(bridge, "_request", request)
        await bridge._recover_mcp(
            front,
            back,
            codex_bridge.DeferredMcpEvent({"result": {"isError": True}}, codex_bridge.McpTarget("other-thread", "probe")),
        )
        await bridge._recover_mcp(
            front,
            back,
            codex_bridge.DeferredMcpEvent({"result": {"isError": True}}, codex_bridge.McpTarget("thread", "probe")),
        )
    assert [call.args[2:] for call in request.await_args_list] == [
        ("mcpServerStatus/list", {"threadId": "thread", "serverName": "probe"}),
        *(
            [("config/mcpServer/reload", {}), ("mcpServerStatus/list", {"threadId": "thread", "serverName": "probe"})]
            if status == "failed"
            else []
        ),
    ]


@pytest.mark.asyncio
async def test_internal_rpc_forwards_and_consumes_an_inflight_tool_response(tmp_path: pathlib.Path) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    bridge._pending_methods[8] = "mcpServer/tool/call"
    bridge._pending_mcp[8] = codex_bridge.McpTarget("thread", "probe")
    front = Mock(spec=codex_transport.RpcChannel)
    front.send = AsyncMock()
    back = Mock(spec=codex_transport.RpcChannel)
    response = {"id": 8, "error": {"code": -32603, "message": "Transport closed"}}

    async def send(message: dict[str, Any]) -> None:
        back.receive = AsyncMock(side_effect=[response, {"id": message["id"], "result": {"data": []}}])

    back.send = AsyncMock(side_effect=send)
    assert await bridge._request(front, back, "mcpServerStatus/list", {}) == {"data": []}
    front.send.assert_awaited_once_with(response)
    assert not bridge._pending_methods
    assert not bridge._pending_mcp
    assert bridge._deferred_mcp.popleft() == codex_bridge.DeferredMcpEvent(response, codex_bridge.McpTarget("thread", "probe"))


def test_unknown_rpc_passes_through_and_envelope_rejects_conflicting_response(tmp_path: pathlib.Path) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    unknown = {"id": "u-1", "method": "experimental/customRpc", "params": {"extra": [1, 2]}, "customField": True}
    assert bridge._from_client(unknown) == unknown

    envelope = codex_transport._Envelope.model_validate(unknown)
    assert envelope.model_dump(exclude_unset=True) == unknown

    with pytest.raises(ValueError, match="resultとerrorが同時"):
        codex_transport._Envelope.model_validate({"id": 1, "result": {}, "error": {"code": -1}})


@pytest.mark.asyncio
async def test_accept_tui_timeout_identifies_tui_connection_stage() -> None:
    stalled = asyncio.Event()

    async def read(_size: int) -> bytes:
        await stalled.wait()
        return b""

    reader = Mock(spec=asyncio.StreamReader)
    reader.read = AsyncMock(side_effect=read)
    writer = Mock(spec=asyncio.StreamWriter)
    writer.wait_closed = AsyncMock()
    with pytest.raises(TimeoutError) as captured:
        async with codex_transport.accept_tui(reader, writer, "token", timeout=0.01):
            pass
    assert codex_launcher._safe_error(captured.value) == "復旧の応答待機が設定した期限に達した（TUIの接続）"


@pytest.mark.parametrize(
    ("stall_method", "expected_stage"),
    [
        ("initialize", "デーモン交代後の再接続と復元 / 初期化: initialize"),
        ("thread/resume", "デーモン交代後の再接続と復元 / 会話の再開: thread/resume"),
        ("thread/turns/list", "デーモン交代後の再接続と復元 / 会話の再開: thread/turns/list"),
        ("mcpServerStatus/list", "デーモン交代後の再接続と復元 / agents_serverの再接続: mcpServerStatus/list"),
        ("turn/start", "デーモン交代後の再接続と復元 / 未完了ターンの継続再開: turn/start"),
    ],
)
@pytest.mark.asyncio
async def test_recovery_timeout_identifies_daemon_handoff_rpc_stage(
    tmp_path: pathlib.Path, stall_method: str, expected_stage: str
) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path, timeout=0.01)
    bridge.state.observe_client({"method": "initialize", "params": {"clientInfo": {"name": "test"}}})
    bridge.state.observe_client({"id": 1, "method": "thread/start", "params": {}})
    bridge.state.observe_server(
        {
            "id": 1,
            "result": {
                "thread": {"id": "thread", "cwd": "/work"},
                "approvalPolicy": "never",
                "sandbox": {"type": "dangerFullAccess"},
            },
        }
    )
    bridge.state.observe_server({"method": "turn/started", "params": {"threadId": "thread", "turn": {"id": "original"}}})
    stalled = asyncio.Event()
    responses: list[dict[str, Any]] = []
    pending_method = ""

    async def send(message: dict[str, Any], **_kwargs: Any) -> None:
        nonlocal pending_method
        method = message["method"]
        pending_method = method
        if method == "initialized" or method == stall_method:
            return
        result: dict[str, Any] = {}
        if method == "thread/resume":
            result = {"thread": {"id": "thread", "cwd": "/work", "status": {"type": "idle"}}}
        elif method == "thread/turns/list":
            result = {"data": [{"id": "original", "status": "inProgress"}]}
        elif method == "mcpServerStatus/list":
            result = {"data": []}
        responses.append({"id": message["id"], "result": result})

    async def receive(**_kwargs: Any) -> dict[str, Any]:
        if pending_method == stall_method:
            await stalled.wait()
        return responses.pop(0)

    front = Mock(spec=codex_transport.RpcChannel)
    back = Mock(spec=codex_transport.RpcChannel)
    front.send = AsyncMock()
    back.send = AsyncMock(side_effect=send)
    back.receive = AsyncMock(side_effect=receive)

    with pytest.raises(TimeoutError) as captured:
        async with bridge._stage_timeout("デーモン交代後の再接続と復元"):
            await bridge._recover(front, back)
    assert codex_launcher._safe_error(captured.value) == f"復旧の応答待機が設定した期限に達した（{expected_stage}）"


@pytest.mark.asyncio
async def test_reconnect_timeout_identifies_proxy_retry_count(tmp_path: pathlib.Path) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path, timeout=0.01)
    bridge.phase = codex_bridge.RecoveryPhase.RECONNECTING
    bridge._reconnect_failures = 2
    stalled = asyncio.Event()
    with pytest.raises(TimeoutError) as captured:
        async with bridge._stage_timeout("デーモン交代後の再接続と復元"):
            await stalled.wait()
    assert codex_launcher._safe_error(captured.value) == (
        "復旧の応答待機が設定した期限に達した（デーモン交代後の再接続と復元 / 制御用プロキシの再接続（接続失敗2回後の再試行））"
    )


def test_run_interactive_prints_timed_out_stage_to_stderr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fail_with_stage(_binary: pathlib.Path, _arguments: list[str], *, timeout: float, full: bool) -> int:
        assert timeout > 0 and not full
        raise TimeoutError("会話開始 / agents_serverの再接続: mcpServerStatus/list")

    monkeypatch.setattr(codex_launcher, "_run", fail_with_stage)
    assert codex_launcher.run_interactive(tmp_path / "codex", []) == 1
    captured = capsys.readouterr()
    assert "復旧の応答待機が設定した期限に達した（会話開始 / agents_serverの再接続: mcpServerStatus/list）" in captured.err


@pytest.mark.parametrize("error", [RuntimeError("reload"), TimeoutError("timeout")])
@pytest.mark.asyncio
async def test_reconnect_failure_warns(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, error: Exception) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    bridge.state = Mock(thread_id="thread")
    bridge._request = AsyncMock(side_effect=[{"data": [{"name": "agents_server", "runtimeStatus": "failed"}]}, error])
    await bridge._reconnect_agents_server(Mock(), Mock())
    assert "agents_server" in caplog.text
    assert type(error).__name__ in caplog.text
