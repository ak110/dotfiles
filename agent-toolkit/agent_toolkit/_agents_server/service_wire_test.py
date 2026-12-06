from agent_toolkit._agents_server import service_wire


def test_control_messages_keep_previous_wire_shapes() -> None:
    assert service_wire.hello({"A": "1"}, "/w", "c1", None) == {
        "environment": {"A": "1"},
        "cwd": "/w",
        "connection_id": "c1",
        "parent_settings": None,
        "forwarder_protocol": 1,
    }
    assert service_wire.READY == {"ready": True, "protocol": 1}
    assert service_wire.rpc_request("ping", {}) == {"kind": "rpc", "operation": "ping", "arguments": {}}
    assert service_wire.redirect({"endpoint": "e"}) == {"kind": "redirect", "target": {"endpoint": "e"}}
    assert service_wire.REDIRECT_ACK == {"kind": "redirect_ack"}


def test_kind_is_none_for_messages_without_kind() -> None:
    assert service_wire.kind({"jsonrpc": "2.0", "id": 1, "result": {}}) is None
    assert service_wire.kind({"kind": 1}) is None
    assert service_wire.kind({"kind": "rpc"}) == service_wire.RPC


def test_resource_events_keep_previous_wire_shapes() -> None:
    assert service_wire.codex_event(service_wire.CODEX_FAILURE, "x") == {"kind": "failure", "value": "x"}
    assert service_wire.codex_event(service_wire.CODEX_NOTIFICATION, {"m": 1}, {"g": 2}) == {
        "kind": "notification",
        "value": {"m": 1},
        "quota_position": {"g": 2},
    }
    assert service_wire.claude_message("encoded") == {"message": "encoded"}
    assert service_wire.CLAUDE_END == {"end": True}
    assert service_wire.claude_error("e", backend_error=False) == {"error": "e", "backend_error": False}
