from __future__ import annotations

import os
import pathlib
from multiprocessing import Pipe
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import service_forward_link, service_transport, service_types
from agent_toolkit._common.runtime_environment import CallerContext


class _Bridge:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        self.answers = False
        self.outputs: list[dict[str, Any]] = []
        self.waits: list[float] = []
        self.link = service_forward_link.Forwarder(CallerContext(dict(os.environ), tmp_path, connection_id="mcp-test"))
        self.server, client = Pipe()
        self.link.peer = client
        self.link.target = cast(service_types.GenerationTarget, {"generation": "G1", "process": "123:owner"})
        monkeypatch.setattr(service_forward_link.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(service_forward_link, "_probe", lambda _target: None if self.answers else "TimeoutError: ping")
        monkeypatch.setattr(self.link.condition, "wait", self.waits.append)
        monkeypatch.setattr(self.link, "output", self.outputs.append)

    def call(self, identifier: int, tool: str) -> None:
        self.link._send(
            {
                "jsonrpc": "2.0",
                "id": identifier,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"start_observation": "a" * 32}},
            }
        )
        assert service_transport.receive(self.server)["id"] == identifier

    def watch(self, seconds: float) -> None:
        self.now += seconds
        self.link._watch_once()

    def reply(self, identifier: int) -> None:
        service_transport.send(self.server, {"jsonrpc": "2.0", "id": identifier, "result": {}})
        self.server.close()
        with pytest.raises(EOFError):
            self.link.receive(self.link.peer)


@pytest.fixture(name="bridge")
def _bridge(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Bridge:
    return _Bridge(tmp_path, monkeypatch)


@pytest.mark.parametrize("elapsed", [0, 31, 185, 209])
def test_start_reply_after_ping_failure_is_returned_once(bridge: _Bridge, elapsed: int) -> None:
    bridge.call(1, "start")
    bridge.watch(10)
    assert not bridge.outputs
    if elapsed:
        bridge.watch(elapsed)
    bridge.reply(1)
    bridge.watch(300)
    assert bridge.outputs == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
    assert not bridge.link._start_stalls


@pytest.mark.parametrize("answers", [False, True])
def test_start_wait_ends_210_seconds_after_the_first_failure(bridge: _Bridge, answers: bool) -> None:
    bridge.call(1, "start")
    bridge.watch(10)
    bridge.answers = answers
    bridge.watch(207)
    assert bridge.waits[-1] == pytest.approx(3)
    bridge.watch(2)
    assert not bridge.outputs
    bridge.watch(1)
    [reply] = bridge.outputs
    assert reply["id"] == 1 and "210秒" in reply["error"]["message"]
    assert "同じ入力の`start`を出し直して" in reply["error"]["data"]["next_action"]
    bridge.reply(1)
    assert len(bridge.outputs) == 1


def test_other_operations_still_end_at_the_first_ping_failure(bridge: _Bridge) -> None:
    bridge.call(1, "start")
    bridge.call(2, "kill")
    bridge.watch(10)
    assert [message["id"] for message in bridge.outputs] == [2]
