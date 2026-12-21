"""旧世代が接続切替の後も接続を閉じない時に、転送プロセスが要求を止めないことを確かめる。

2026-12-13、旧世代から切替を受けた転送プロセスが旧接続の受信を続け、届いたMCPの要求を期限なく待たせた。
WI 20261213-144739-001。  pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from multiprocessing import Pipe
from typing import Any

import pytest

from agent_toolkit._agents_server import service_forward_link, service_transport, service_wire
from agent_toolkit._common.runtime_environment import CallerContext

pytestmark = pytest.mark.timeout(30)

_WAIT = 5.0


class _Harness:
    """旧接続と新接続を用意し、`service_forward.forward`の受信・切離し・再接続の順に転送を進める。  pyfltr: allow-comment"""

    def __init__(self, tmp_path, monkeypatch: pytest.MonkeyPatch, *, reconnect: bool = True) -> None:
        self.bridge = service_forward_link.Forwarder(CallerContext(dict(os.environ), tmp_path, connection_id="mcp-test"))
        self.messages: list[dict] = []
        self.outputs = threading.Condition()
        monkeypatch.setattr(self.bridge, "output", self._output)
        self.old_server, old_client = Pipe()
        self.new_server, self.new_client = Pipe()
        self.old_client = old_client
        self.bridge.peer = old_client
        self.bridge.startup_messages = None
        self.reconnect = reconnect
        self.left_old = threading.Event()
        self.loop = threading.Thread(target=self._forward, daemon=True)

    def _output(self, message: dict) -> None:
        with self.outputs:
            self.messages.append(message)
            self.outputs.notify_all()

    def _forward(self) -> None:
        with contextlib.suppress(EOFError, OSError):
            self.bridge.receive(self.old_client)
        self.bridge.detach(self.old_client)
        self.left_old.set()
        if not self.reconnect:
            return
        if self.bridge.attach(self.new_client):
            with contextlib.suppress(EOFError, OSError):
                self.bridge.receive(self.new_client)

    def redirect_old(self) -> None:
        """旧世代として切替を送ってACKを受け取り、その後も接続を開いたままにする。  pyfltr: allow-comment"""
        service_transport.send(self.old_server, service_wire.redirect({"generation": "new"}))
        assert self.old_server.poll(_WAIT)
        assert service_transport.receive(self.old_server) == service_wire.REDIRECT_ACK

    def accept_new(self) -> None:
        assert self.new_server.poll(_WAIT)
        assert "connection_id" in service_transport.receive(self.new_server)
        service_transport.send(self.new_server, service_wire.READY)

    def dispatch(self, message: dict) -> threading.Thread:
        thread = threading.Thread(target=self.bridge._handle_line, args=(_line(message),), daemon=True)
        thread.start()
        return thread

    def wait_output(self, identifier: Any) -> dict:
        with self.outputs:
            assert self.outputs.wait_for(
                lambda: any(message.get("id") == identifier for message in self.messages), timeout=_WAIT
            ), f"要求{identifier}の応答が{_WAIT}秒以内に返らない: {self.messages}"
            return next(message for message in self.messages if message.get("id") == identifier)

    def close(self) -> None:
        self.bridge.close()
        for connection in (self.old_server, self.new_server, self.new_client):
            connection.close()
        if self.loop.is_alive():
            self.loop.join(_WAIT)


def _line(message: dict) -> bytes:
    return json.dumps(message).encode()


def _call(identifier: int, name: str = "show") -> dict:
    return {"jsonrpc": "2.0", "id": identifier, "method": "tools/call", "params": {"name": name, "arguments": {}}}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    created: list[_Harness] = []

    def make(**options: Any) -> _Harness:
        created.append(_Harness(tmp_path, monkeypatch, **options))
        return created[-1]

    yield make
    for item in created:
        item.close()


def test_request_after_redirect_reaches_current_generation_while_old_keeps_connection(harness) -> None:
    """切替の後に届いた要求は、旧世代が接続を閉じなくても新しい受付世代で処理される。  pyfltr: allow-comment"""
    item = harness()
    item.loop.start()
    item.redirect_old()
    assert item.left_old.wait(_WAIT), "切替のACKの後に旧接続の受信から抜けない"
    item.accept_new()
    item.dispatch(_call(1))
    assert item.new_server.poll(_WAIT)
    assert service_transport.receive(item.new_server)["id"] == 1
    service_transport.send(item.new_server, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})
    assert item.wait_output(1) == {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}
    if item.old_server.poll(0.1):
        with pytest.raises(EOFError):
            service_transport.receive(item.old_server)


def test_reply_for_request_sent_before_redirect_is_kept(harness) -> None:
    """切替の前に旧世代へ送った要求の応答は旧接続で受け取り、その後の要求は新しい受付世代へ送る。  pyfltr: allow-comment"""
    item = harness()
    item.loop.start()
    item.dispatch(_call(1)).join(_WAIT)
    assert item.old_server.poll(_WAIT)
    assert service_transport.receive(item.old_server)["id"] == 1
    item.redirect_old()
    waiting = item.dispatch(_call(2))
    assert not item.left_old.wait(0.2), "送信済みの要求の応答を待たずに旧接続から抜けた"
    service_transport.send(item.old_server, {"jsonrpc": "2.0", "id": 1, "result": {"content": []}})
    assert item.wait_output(1)["result"] == {"content": []}
    assert item.left_old.wait(_WAIT)
    item.accept_new()
    assert item.new_server.poll(_WAIT)
    assert service_transport.receive(item.new_server)["id"] == 2
    service_transport.send(item.new_server, {"jsonrpc": "2.0", "id": 2, "result": {"content": []}})
    assert item.wait_output(2)["result"] == {"content": []}
    waiting.join(_WAIT)
    assert [message["id"] for message in item.messages] == [1, 2]


@pytest.mark.parametrize("name", ["show", "send_message"])
def test_request_without_reachable_generation_fails_within_limit(harness, monkeypatch, name) -> None:
    """切替の後に新しい受付世代へつながらない間の要求は、上限時間内に未送信の失敗と次の操作を返す。  pyfltr: allow-comment"""
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 0.3)
    monkeypatch.setattr(service_forward_link.service_forward_delivery, "DEFAULT_SEND_MESSAGE_TIMEOUT", 0.5)
    item = harness(reconnect=False)
    item.loop.start()
    item.redirect_old()
    assert item.left_old.wait(_WAIT)
    item.dispatch(_call(3, name))
    reply = item.wait_output(3)
    assert "未送信" in reply["error"]["message"]
    assert reply["error"]["data"]["next_action"]
    item.dispatch(_call(4)).join(_WAIT)
    assert "未送信" in item.wait_output(4)["error"]["message"], "先の要求の失敗の後に読み取りが止まった"


def test_startup_flush_waiting_for_peer_does_not_block_later_requests(harness, monkeypatch) -> None:
    """起動時の保留分の送信が送信先を待つ間も、後続の要求は上限時間内に応答を受け取る。  pyfltr: allow-comment"""
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 0.3)
    item = harness(reconnect=False)
    item.bridge.peer = None
    with item.bridge.condition:
        item.bridge._flushing = True
    flush = threading.Thread(target=item.bridge._flush_startup, args=([(_call(5), False)],), daemon=True)
    flush.start()
    item.dispatch(_call(6))
    assert "未送信" in item.wait_output(5)["error"]["message"]
    assert "未送信" in item.wait_output(6)["error"]["message"]
    flush.join(_WAIT)


def test_cancel_after_redirect_allows_next_call(harness):
    item = harness()
    item.loop.start()
    item.bridge._send(_call(1))
    assert service_transport.receive(item.old_server)["id"] == 1
    item.redirect_old()
    item.dispatch({"method": "notifications/cancelled", "params": {"requestId": 1}}).join(_WAIT)
    assert item.left_old.wait(_WAIT)
    item.accept_new()
    item.dispatch(_call(2))
    assert item.new_server.poll(_WAIT)
    assert service_transport.receive(item.new_server)["id"] == 2
    service_transport.send(item.new_server, {"id": 2, "result": {}})
    assert item.wait_output(2)["result"] == {}
