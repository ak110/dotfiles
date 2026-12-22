from __future__ import annotations

import pathlib
import threading
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import service_forward_link, service_rpc, service_transport
from agent_toolkit._common import runtime_environment


@pytest.fixture
def delivery(monkeypatch: pytest.MonkeyPatch):
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    peer = object()
    bridge.peer = peer
    bridge.target = {"generation": "G1", "process": "123:owner", "endpoint": "unused"}
    failed_probe = threading.Event()
    generic_error = threading.Event()
    delivery_reply = threading.Event()
    sent: list[dict] = []
    received: list[dict] = []

    def probe(_target: dict) -> str:
        failed_probe.set()
        return "TimeoutError: 応答なし"

    def output(message: dict) -> None:
        received.append(message)
        (generic_error if message["id"] == 2 else delivery_reply).set()

    def send(tool: str, identifier: int, *, timeout: float) -> None:
        bridge._send(
            {
                "jsonrpc": "2.0",
                "id": identifier,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"session_id": "child", "timeout": timeout}},
            }
        )

    def receive(message: dict) -> None:
        incoming = iter([message])

        def next_message(_peer: Any) -> dict:
            try:
                return next(incoming)
            except StopIteration:
                raise EOFError from None

        monkeypatch.setattr(service_transport, "receive", next_message)
        with pytest.raises(EOFError):
            bridge.receive(peer)

    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 0.04)
    monkeypatch.setattr(service_forward_link, "_probe", probe)
    monkeypatch.setattr(service_rpc, "request_sync", _ping_without_reply)
    monkeypatch.setattr(bridge, "output", output)
    monkeypatch.setattr(service_transport, "send", lambda _peer, message: sent.append(message))
    monkeypatch.setattr(service_transport, "disconnect", lambda _peer: None)
    bridge.watchdog.start()
    try:
        yield bridge, send, receive, sent, received, failed_probe, generic_error, delivery_reply
    finally:
        bridge.close()
        bridge.watchdog.join()


def _ping_without_reply(_target: dict, operation: str, _arguments: dict, *, timeout: float) -> None:
    assert operation == "ping" and timeout > 0
    raise TimeoutError("応答なし")


@pytest.mark.parametrize(
    "response",
    [{"result": {"structuredContent": {"delivery": "steered"}}}, {"error": {"code": -32000, "message": "追送は未配送です"}}],
    ids=["accepted", "not-delivered"],
)
def test_send_message_returns_the_matching_reply_after_failed_ping(delivery, response: dict) -> None:
    _, send, receive, sent, observed, failed_probe, generic_error, delivery_reply = delivery
    send("send_message", 1, timeout=3)
    send("show", 2, timeout=3)
    assert failed_probe.wait()
    assert generic_error.wait()
    assert "server_generations" in observed[0]["error"]["data"]["next_action"]
    assert not delivery_reply.is_set()
    original = {"jsonrpc": "2.0", "id": 1, **response}
    receive(original)
    assert [item for item in observed if item["id"] == 1] == [original]
    assert [item["id"] for item in sent] == [1, 2]


def test_send_message_timeout_is_uncertain_and_drops_the_delayed_reply(delivery) -> None:
    _, send, receive, sent, observed, _, _, delivery_reply = delivery
    send("send_message", 1, timeout=0.15)
    assert delivery_reply.wait()
    error = observed[0]["error"]
    assert "未確定" in error["message"]
    assert "delivery_id" in error["data"]
    assert f"--delivery-id {error['data']['delivery_id']}" in error["data"]["next_action"]
    assert "atk agents show child" in error["data"]["next_action"]
    receive({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"delivery": "steered"}}})
    assert len(observed) == 1
    assert [item["id"] for item in sent] == [1]


def test_send_message_deadline_does_not_wait_for_a_probe_of_another_operation(monkeypatch, delivery) -> None:
    _, send, _, sent, observed, _, generic_error, delivery_reply = delivery
    probed, release = threading.Event(), threading.Event()

    def slow_probe(_target: dict) -> str:
        probed.set()
        assert release.wait()
        return "TimeoutError: 応答なし"

    monkeypatch.setattr(service_forward_link, "_probe", slow_probe)
    send("show", 2, timeout=3)
    try:
        assert probed.wait()
        send("send_message", 1, timeout=0.15)
        assert delivery_reply.wait()
        assert not generic_error.is_set()
        assert observed[0]["id"] == 1 and "未確定" in observed[0]["error"]["message"]
    finally:
        release.set()
    assert generic_error.wait()
    assert [item["id"] for item in sent] == [2, 1]


@pytest.mark.parametrize("prior_ping_succeeded", [False, True], ids=["no-prior-ping", "earlier-ping-succeeded"])
def test_send_message_deadline_does_not_wait_for_a_stuck_delivery_ping(
    monkeypatch, delivery, prior_ping_succeeded: bool
) -> None:
    bridge, send, _, sent, observed, _, _, delivery_reply = delivery
    probed, release = threading.Event(), threading.Event()
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 30.0)

    def blocked_ping(_target: dict, operation: str, _arguments: dict, *, timeout: float) -> None:
        assert operation == "ping" and 0 < timeout <= 0.25
        probed.set()
        assert release.wait()

    monkeypatch.setattr(service_rpc, "request_sync", blocked_ping)
    try:
        send("send_message", 1, timeout=0.5)
        if prior_ping_succeeded:
            bridge._peer_health.observe(time.monotonic(), True)
        assert probed.wait()
        assert delivery_reply.wait()
        assert not release.is_set()
        assert len(sent) == len(observed) == 1 and "未確定" in observed[0]["error"]["message"]
    finally:
        release.set()


def test_newer_failed_ping_invalidates_a_successful_delivery_ping(monkeypatch, delivery) -> None:
    bridge, send, receive, sent, observed, _, ordinary_reply, delivery_reply = delivery
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 10.0)
    monkeypatch.setattr(service_rpc, "request_sync", lambda *args, **kwargs: {})
    send("send_message", 1, timeout=0.5)
    deadline = bridge.delivery_deadlines[1]
    deadline._probe.cancel()
    deadline._check_service(bridge.target)
    assert not deadline.requires_fallback()
    send("show", 2, timeout=0.5)
    with bridge.condition:
        for key in (1, 2):
            bridge.sent_at[key] -= 20.0
        bridge.condition.notify()
    assert ordinary_reply.wait()
    assert delivery_reply.wait()
    assert [item["id"] for item in sent] == [1, 2]
    assert len([item for item in observed if item["id"] == 1]) == 1
    assert "未確定" in next(item["error"]["message"] for item in observed if item["id"] == 1)
    receive({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"delivery": "steered"}}})
    assert [item["id"] for item in observed].count(1) == 1


def test_monitor_can_end_a_previously_healthy_request_without_other_operations(monkeypatch, delivery) -> None:
    bridge, send, _, sent, observed, _, _, delivery_reply = delivery
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 10.0)
    monkeypatch.setattr(service_rpc, "request_sync", lambda *args, **kwargs: {})
    send("send_message", 1, timeout=30)
    deadline = bridge.delivery_deadlines[1]
    deadline.cancel()
    deadline._check_service(bridge.target)
    deadline.at = 0
    bridge._expire_delivery(1, deadline)
    assert not observed

    with bridge.condition:
        deadline.probe_at = 0
        bridge.sent_at[1] -= 20.0
        bridge.condition.notify()
    assert delivery_reply.wait()
    assert len(sent) == len(observed) == 1
    assert "未確定" in observed[0]["error"]["message"]


@pytest.mark.parametrize("newest", [True, False], ids=["recover", "become-unresponsive"])
def test_peer_health_ignores_stale_probe_results(delivery, newest: bool) -> None:
    bridge, send, _, _, _, _, _, _ = delivery
    send("send_message", 1, timeout=30)
    deadline = bridge.delivery_deadlines[1]
    probe = time.monotonic()
    previous = bridge._peer_health
    previous.observe(probe + 1, newest)
    previous.observe(probe, not newest)
    assert deadline.requires_fallback() == (not newest)

    bridge.detach(bridge.peer)
    bridge.take_unresolved()
    bridge.peer = object()
    send("send_message", 1, timeout=30)
    previous.observe(probe + 2, False)
    assert not bridge.delivery_deadlines[1].requires_fallback()


@pytest.mark.parametrize("expired", [False, True], ids=["before-deadline", "at-deadline"])
def test_send_message_receive_and_due_callback_settle_only_once(delivery, expired: bool) -> None:
    bridge, send, receive, sent, observed, _, _, _ = delivery
    send("send_message", 1, timeout=30)
    deadline = bridge.delivery_deadlines[1]
    if expired:
        deadline._check_service(bridge.target)
        deadline.at = 0
    original = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"delivery": "steered"}}}
    receive(original)
    bridge._expire_delivery(1, deadline)
    assert len(observed) == 1
    if expired:
        assert "未確定" in observed[0]["error"]["message"]
    else:
        assert observed[0] == original
    assert len(sent) == 1


def test_disconnect_keeps_the_existing_unresolved_path_and_a_stale_timer_cannot_claim_the_next_peer(delivery) -> None:
    bridge, send, receive, sent, observed, _, _, _ = delivery
    send("send_message", 1, timeout=30)
    old = bridge.delivery_deadlines[1]
    bridge.detach(bridge.peer)
    bridge._expire_delivery(1, old)
    assert bridge.take_unresolved() == ((1, "tools/call"),)
    assert not observed and not bridge.delivery_deadlines

    bridge.peer = object()
    send("send_message", 1, timeout=30)
    bridge._expire_delivery(1, old)
    original = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"delivery": "reply_started"}}}
    receive(original)
    assert observed == [original]
    assert [item["id"] for item in sent] == [1, 1]


@pytest.mark.parametrize("outcome", ["未配送", "後処理未確定"], ids=["admission-timeout", "post-delivery-timeout"])
def test_healthy_ping_leaves_the_service_in_charge_of_its_timeout(monkeypatch, delivery, outcome: str) -> None:
    bridge, send, receive, sent, observed, _, _, _ = delivery
    monkeypatch.setattr(service_rpc, "request_sync", lambda *args, **kwargs: {})
    send("send_message", 1, timeout=30)
    deadline = bridge.delivery_deadlines[1]
    deadline._check_service(bridge.target)
    deadline.at = 0
    bridge._expire_delivery(1, deadline)
    original = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": outcome}]}}
    receive(original)
    assert observed == [original]
    assert len(sent) == 1


@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
@pytest.mark.parametrize("responds", [True, False], ids=["matching-result", "no-reply"])
def test_delivery_settles_while_later_send_is_blocked(monkeypatch, delivery, startup: bool, responds: bool) -> None:
    bridge, _, receive, sent, observed, _, _, replied = delivery
    blocked, release = threading.Event(), threading.Event()
    first = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "send_message", "arguments": {"session_id": "child", "timeout": 0.5}},
    }
    later = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "show", "arguments": {}}}

    def send_frame(_peer: Any, message: dict) -> None:
        sent.append(message)
        if message["id"] == 2:
            blocked.set()
            assert release.wait()

    monkeypatch.setattr(service_transport, "send", send_frame)

    def dispatch() -> None:
        if startup:
            bridge._flush_startup([(first, False), (later, False)])
        else:
            bridge._dispatch(first)
            bridge._dispatch(later)

    sender = threading.Thread(target=dispatch, daemon=True)
    sender.start()
    try:
        assert blocked.wait()
        original = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"delivery": "steered"}}}
        if responds:
            receive(original)
        assert replied.wait()
        assert not release.is_set()
        assert [item["id"] for item in sent] == [1, 2]
        own = [item for item in observed if item["id"] == 1]
        assert len(own) == 1
        if responds:
            assert own[0] == original
        else:
            assert "未確定" in own[0]["error"]["message"]
            receive(original)
            assert [item for item in observed if item["id"] == 1] == own
    finally:
        release.set()
        sender.join()


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("start", {"start_observation": "a" * 32}, "同じ入力の`start`を出し直して"),
        ("start", {}, "同じ`start`は再送しないでください"),
        ("kill", {"session_id": "child"}, "同じ`session_id`へ`kill`を出し直して"),
        ("stop", {"session_id": "child"}, "同じ`session_id`へ`stop`を出し直して"),
    ],
    ids=["start-with-observation", "start-without-observation", "kill", "stop"],
)
def test_stalled_tools_call_returns_tool_specific_next_action(
    monkeypatch: pytest.MonkeyPatch, delivery, tool: str, arguments: dict[str, Any], expected: str
) -> None:
    bridge, _, _, _, observed, failed_probe, generic_error, _ = delivery
    monkeypatch.setattr(service_forward_link, "START_WAIT_SECONDS", 0.05)
    bridge._dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
    assert failed_probe.wait()
    assert generic_error.wait()
    assert expected in observed[0]["error"]["data"]["next_action"]
