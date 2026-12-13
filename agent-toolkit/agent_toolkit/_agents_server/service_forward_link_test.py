from __future__ import annotations

import contextlib
import os
import threading
from multiprocessing import Pipe

import pytest

from agent_toolkit._agents_server import service_forward_link, service_transport
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.parametrize(("local", "order"), [(False, [2]), (True, [2]), (True, [2, 3]), (True, [3, 2]), (False, [])])
def test_input_eof_during_initialize(tmp_path, local, order, monkeypatch):
    bridge = service_forward_link.Forwarder(CallerContext(dict(os.environ), tmp_path, connection_id="mcp-test"))
    os.close(bridge._stdin)
    bridge._stdin, writer = os.pipe()
    messages = []
    monkeypatch.setattr(bridge, "output", messages.append)
    server, client = Pipe()
    bridge.peer = client

    def receive():
        with contextlib.suppress(EOFError, OSError):
            bridge.receive(client)

    waiting = threading.Event()
    wait = bridge.condition.wait

    def observe_wait(timeout=None):
        if timeout is not None:
            waiting.set()
        return wait(timeout)

    monkeypatch.setattr(bridge.condition, "wait", observe_wait)
    if not order:
        monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 0.1)
    pump = threading.Thread(target=receive, daemon=True)
    try:
        bridge._send({"jsonrpc": "2.0", "method": "initialize", "id": 2}, already_replied=local)
        assert service_transport.receive(server)["id"] == 2
        if 3 in order:
            bridge._send({"jsonrpc": "2.0", "method": "ping", "id": 3})
            assert service_transport.receive(server)["id"] == 3
        pump.start()
        os.close(writer)
        bridge.reader.start()
        assert waiting.wait(3)
        for identifier in order:
            service_transport.send(server, {"jsonrpc": "2.0", "id": identifier, "result": {}})
            with bridge.condition:
                assert bridge.condition.wait_for(
                    lambda key=identifier: key not in bridge.pending and key not in bridge.local_replies,
                    timeout=3,
                )
        bridge.reader.join(3)
        pump.join(3)
        assert bridge.input_closed and not pump.is_alive()
        assert [message["id"] for message in messages] == [i for i in order if not local or i != 2]
        if not order:
            assert isinstance(bridge.failure, TimeoutError)
        else:
            assert bridge.failure is None
    finally:
        bridge.close()
        server.close()
