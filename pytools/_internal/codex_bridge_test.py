"""復旧RPC待機中のユーザー操作と、続行判定の照合を検証する。"""

import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from pytools._internal import codex_bridge, codex_recovery, codex_transport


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
    """委譲復元中の新入力や中断を、復旧前の実行状態で上書きしない。

    時機の網羅はIPCを代用して行う。公開起動からの実プロセス境界はcodex_launcher_test.pyが担う。
    """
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
                # IPC待機中の入力時機を固定し、実プロセスの起動を網羅ケースへ重ねない。
                bridge._from_client({"method": event, "params": {"threadId": "thread"}})  # pylint: disable=protected-access
        responses.append({"id": message["id"], "result": result})

    async def receive(**_kwargs: Any) -> dict[str, Any]:
        return responses.pop(0)

    front = Mock(spec=codex_transport.RpcChannel)
    back = Mock(spec=codex_transport.RpcChannel)
    front.send = AsyncMock()
    back.send = AsyncMock(side_effect=send)
    back.receive = AsyncMock(side_effect=receive)

    await bridge._recover(front, back)  # pylint: disable=protected-access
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
        codex_bridge.RecoveryPhase.RESTORING_DELEGATIONS,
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
        )  # pylint: disable=protected-access
        await bridge._recover_mcp(
            front,
            back,
            codex_bridge.DeferredMcpEvent({"result": {"isError": True}}, codex_bridge.McpTarget("thread", "probe")),
        )  # pylint: disable=protected-access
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
    bridge._pending_methods[8] = "mcpServer/tool/call"  # pylint: disable=protected-access
    bridge._pending_mcp[8] = codex_bridge.McpTarget("thread", "probe")  # pylint: disable=protected-access
    front = Mock(spec=codex_transport.RpcChannel)
    front.send = AsyncMock()
    back = Mock(spec=codex_transport.RpcChannel)
    response = {"id": 8, "error": {"code": -32603, "message": "Transport closed"}}

    async def send(message: dict[str, Any]) -> None:
        back.receive = AsyncMock(side_effect=[response, {"id": message["id"], "result": {"data": []}}])

    back.send = AsyncMock(side_effect=send)
    assert await bridge._request(front, back, "mcpServerStatus/list", {}) == {"data": []}  # pylint: disable=protected-access
    front.send.assert_awaited_once_with(response)
    assert not bridge._pending_methods  # pylint: disable=protected-access
    assert not bridge._pending_mcp  # pylint: disable=protected-access
    assert bridge._deferred_mcp.popleft() == codex_bridge.DeferredMcpEvent(response, codex_bridge.McpTarget("thread", "probe"))  # pylint: disable=protected-access


def test_unknown_rpc_passes_through_and_envelope_rejects_conflicting_response(tmp_path: pathlib.Path) -> None:
    bridge = codex_bridge.RecoveryBridge("codex", {}, tmp_path)
    unknown = {"id": "u-1", "method": "experimental/customRpc", "params": {"extra": [1, 2]}, "customField": True}
    assert bridge._from_client(unknown) == unknown  # pylint: disable=protected-access

    envelope = codex_transport._Envelope.model_validate(unknown)  # pylint: disable=protected-access
    assert envelope.model_dump(exclude_unset=True) == unknown

    with pytest.raises(ValueError, match="resultとerrorが同時"):
        codex_transport._Envelope.model_validate({"id": 1, "result": {}, "error": {"code": -1}})  # pylint: disable=protected-access
