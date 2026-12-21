"""管理サービス層が配送前に断った`send_message`の拒否文が`配送区分:`の行を持ち、起こしがそれに従う。  pyfltr: allow-comment

区分の行が無い拒否は、process-loopの起こしを成否未確定の保留にする。
送り直せる拒否は`resendable`で起こしの送り直しへ、その宛先へ送れない拒否は`rejected`で交代へ進む。
`send_message`以外の操作の拒否には区分の行を付けない。
"""

from __future__ import annotations

import contextlib
import pathlib
import subprocess
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import delegation_ownership, service_force, service_rpc, service_transport
from agent_toolkit._agents_server.launch_requests_continuation import continuation_prompt
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._atk.loop import runner, supervisor_records
from agent_toolkit._common import delivery_class, runtime_environment
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.runtime_environment import CallerContext

_CASES = ["fenced", "owner-probe", "unconfirmed-owner", "operation-lock", "transferred"]
_EXPECTED = {
    "fenced": delivery_class.RESENDABLE,
    "owner-probe": delivery_class.RESENDABLE,
    "unconfirmed-owner": delivery_class.RESENDABLE,
    "operation-lock": delivery_class.RESENDABLE,
    "transferred": delivery_class.REJECTED,
}


def _arrange(case: str, coordinator: Any, session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = coordinator.managers.conversations["parent"].manager

    @contextlib.asynccontextmanager
    async def scope(_params: CallToolRequestParams, **_kwargs: Any):
        yield manager

    monkeypatch.setattr(coordinator.managers, "scope", scope)
    if case == "fenced":
        monkeypatch.setattr(service_force, "_launch_fence", lambda _root, identifier: {identifier: "active:stop"})
        monkeypatch.setattr(service_force, "_active_launch_fence", lambda value: value.startswith("active:"))
    elif case == "owner-probe":
        manager.sessions.clear()
        monkeypatch.setattr(coordinator, "_owner", AsyncMock(return_value={"generation": "G1", "epoch": 1, "process": "1:old"}))

        async def request(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("所有世代が応答しない")

        monkeypatch.setattr(service_rpc, "request", request)
        monkeypatch.setattr(service_transport, "process_alive", lambda _process: True)
    elif case == "unconfirmed-owner":
        coordinator._uncertain[session.session_id] = "移譲の結果を確定できない"
    elif case == "operation-lock":

        @contextlib.asynccontextmanager
        async def busy(*_args: Any, **_kwargs: Any):
            raise OSError("先行の操作がロックを保持している")
            yield

        monkeypatch.setattr(delegation_ownership, "operation_lock", busy)
    else:
        transfer = delegation_ownership.Transfer(session.session_id, "other-owner", "other-owner", "", "")
        monkeypatch.setattr(delegation_ownership, "lookup", lambda *_args, **_kwargs: transfer)


async def _call(coordinator: Any, tmp_path: pathlib.Path, name: str, arguments: dict[str, Any]) -> str:
    params = CallToolRequestParams(name=name, arguments=arguments)
    with runtime_environment.bind(CallerContext({}, tmp_path)):
        result = await coordinator.call_tool(None, params)
    assert result.is_error
    return result.content[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES)
async def test_service_rejection_of_send_message_carries_delivery_class(
    case: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    _arrange(case, coordinator, session, monkeypatch)
    text = await _call(coordinator, tmp_path, "send_message", {"session_id": session.session_id, "prompt": "続ける"})
    assert delivery_class.parse(text) == _EXPECTED[case], text
    assert "次の操作" in text

    # pyfltr: allow-comment 同じ拒否文を`atk agents send-message`の出力として起こしの判定へ渡す。
    failed = subprocess.CompletedProcess([], 1, text, "")
    monkeypatch.setattr(runner.children, "ensure_service", lambda _session_id: None)
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: failed)
    operations = runner.AgentsOperations(tmp_path)
    monkeypatch.setattr(operations, "_wake_mark", lambda *_args: None)
    resendable = _EXPECTED[case] == delivery_class.RESENDABLE
    assert operations.send("orchestrator", "起こす") == ("send_failed" if resendable else supervisor_records.UNRESUMABLE)
    assert operations.send_wake("orchestrator", "起こす", "delivery-1") == (
        supervisor_records.WakeResult.RETRY if resendable else supervisor_records.WakeResult.HANDOFF
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["operation-lock", "transferred"])
async def test_service_rejection_of_other_operations_has_no_delivery_class(
    case: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    _arrange(case, coordinator, session, monkeypatch)
    text = await _call(coordinator, tmp_path, "kill", {"session_id": session.session_id})
    assert delivery_class.parse(text) is None, text


@pytest.mark.parametrize(("tool", "expected"), [("send_message", delivery_class.RESENDABLE), ("kill", None), ("stop", None)])
def test_unsent_call_classifies_only_send_message(tool: str, expected: str | None) -> None:
    error = service_rpc.unsent_call(tool, service_rpc.RequestNotSentError("接続口が閉じている"))
    assert delivery_class.parse(error.message) == expected


@pytest.mark.parametrize(
    "arguments",
    [{"prompt": "続ける", "supplement": "補足"}, {"prompt": None}],
    ids=["supplement-without-instruction", "no-body"],
)
def test_body_construction_input_defect_is_rejected(arguments: dict[str, Any]) -> None:
    with pytest.raises(ActionableError) as raised:
        continuation_prompt("起動の指示", (), **arguments)
    assert delivery_class.classify(raised.value) == delivery_class.REJECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("path_kind", ["move-exception", "move-declined", "local-uncertain"])
@pytest.mark.parametrize(
    "handoff_state",
    ["registry-successor", "start-request-successor", "start-request-pending", "unknown-successor"],
)
async def test_undelivered_send_message_reports_confirmed_successor_or_verification_steps(
    path_kind: str,
    handoff_state: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未配送の追送は確定した後任IDを案内し、不明なら推測せず確認方法を示す。  pyfltr: allow-comment"""
    import json

    from agent_toolkit._agents_server.service_start_requests import StartRequests
    from agent_toolkit._common import session_registry

    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    predecessor = "21c4c7bd-1111-4111-8111-111111111111"
    successor = "99999999-2222-4222-8222-222222222222"
    session.session_id = predecessor
    conversation = coordinator.managers.conversations["parent"]
    manager = conversation.manager
    manager.sessions = {predecessor: session}
    manager.launcher_session_id = lambda: "parent"
    coordinator.directory = tmp_path / "services" / "agents-server"
    coordinator.start_requests = StartRequests(coordinator.directory, "1:owner")

    @contextlib.asynccontextmanager
    async def scope(_params: CallToolRequestParams, **_kwargs: Any):
        yield manager

    monkeypatch.setattr(coordinator.managers, "scope", scope)
    conversation.started_children.add(predecessor)

    if handoff_state == "registry-successor":
        monkeypatch.setattr(
            session_registry,
            "handoff_successor",
            lambda session_id, **_kw: successor if session_id == predecessor else None,
        )
    else:
        monkeypatch.setattr(session_registry, "handoff_successor", lambda *_a, **_kw: None)

    if handoff_state in {"start-request-successor", "start-request-pending"}:
        coordinator.start_requests.directory.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "owner": "parent",
            "digest": "handoff",
            "process": "1:owner",
            "state": "started" if handoff_state == "start-request-successor" else "pending",
            "cwd": str(tmp_path),
            "attempt": 1,
        }
        if handoff_state == "start-request-successor":
            record["result"] = {"session_id": successor, "cwd": str(tmp_path), "model_type": "execute"}
        else:
            monkeypatch.setattr("agent_toolkit._agents_server.service_start_requests.process_alive", lambda _p: True)
        (coordinator.start_requests.directory / f"handoff-{predecessor}").write_text(json.dumps(record), encoding="utf-8")

    if path_kind in {"move-exception", "move-declined"}:
        manager.sessions.clear()
        owner_target = {"generation": "G1", "epoch": 1, "process": "1:old", "server_instance": "G1"}
        monkeypatch.setattr(coordinator, "_owner", AsyncMock(return_value=owner_target))
        monkeypatch.setattr(coordinator, "_owns", AsyncMock(return_value=True))
        monkeypatch.setattr(service_rpc, "forward_tool_call", AsyncMock(return_value={"move_required": True}))
        if path_kind == "move-exception":
            monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=ConnectionRefusedError("G1 vanished")))
        else:
            monkeypatch.setattr(service_rpc, "request", AsyncMock(return_value={"moved": False}))
    else:
        coordinator._uncertain[predecessor] = "移譲結果を照合中"

    text = await _call(coordinator, tmp_path, "send_message", {"session_id": predecessor, "prompt": "続ける"})
    assert "未配送" in text

    if handoff_state in {"registry-successor", "start-request-successor"}:
        assert successor in text
        assert f"後任 {successor}" in text
        assert delivery_class.parse(text) == delivery_class.REJECTED
    elif handoff_state == "start-request-pending":
        assert successor not in text
        assert f"handoff-{predecessor}" in text
        assert "start_status" in text
        assert delivery_class.parse(text) == delivery_class.REJECTED
    else:
        assert successor not in text
        assert "後任 " not in text
        assert "show" in text
        assert "handoff_successor" in text
        assert delivery_class.parse(text) == delivery_class.RESENDABLE
