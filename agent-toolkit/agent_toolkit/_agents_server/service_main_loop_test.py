import asyncio
import json
import os
import pathlib
import subprocess
import sys
import threading

import pytest

from agent_toolkit._agents_server import service, service_transport
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment

pytestmark = pytest.mark.timeout(20)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_main_loop_survives_transient_registry_read_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付世代の一時的な読み取りの失敗では管理サービスを止めず、次の周回で確かめ直す。  pyfltr: allow-comment

    2026-12-05、試験の故障注入が主ループの退役判定へ漏れ、`OSError`で管理サービスごと終了した。
    共有ファイルの一時的な読み取りの失敗は実運用でも起きうる。
    """
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    GenerationRegistry(directory).reserve("old", tmp_path / "old", "1.0.0")
    current = ServiceCoordinator._current
    failures: list[str] = []

    def flaky(self: ServiceCoordinator) -> dict:
        if len(failures) < 3:
            failures.append(self.generation)
            raise OSError("受付世代を一時的に読めない")
        return current(self)

    monkeypatch.setattr(ServiceCoordinator, "_current", flaky)
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "old", stop=stop))
    try:
        async with asyncio.timeout(10):
            while len(failures) < 3 and not serving.done():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.6)
        assert not serving.done()
    finally:
        stop.set()
        async with asyncio.timeout(10):
            await serving


def _forward_until_closed(
    directory: pathlib.Path, caller: runtime_environment.CallerContext, connection_id: str, connected: threading.Event
) -> list[str]:
    """転送側として接続し、切替の通知にACKを返した後も自分からは閉じず、管理サービスが閉じるまで受け取る。

    pyfltr: allow-comment
    """
    ready = json.loads((directory / "old.json").read_text(encoding="utf-8"))
    events: list[str] = []
    with service_transport.connect(ready["endpoint"], ready["process"]) as peer:
        service_transport.send(
            peer,
            {
                "environment": dict(caller.environment),
                "cwd": str(caller.cwd),
                "connection_id": connection_id,
                "parent_settings": caller.parent_settings,
                "forwarder_protocol": 1,
            },
        )
        assert peer.poll(10) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
        connected.set()
        try:
            while peer.poll(10):
                packet = service_transport.receive(peer)
                if packet.get("kind") == "redirect":
                    events.append(f"redirect:{packet['target']['generation']}")
                    service_transport.send(peer, {"kind": "redirect_ack"})
        except EOFError, OSError:
            events.append("closed")
    return events


async def _retire_with_forwarders(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, connection_ids: list[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """旧世代へ転送側を接続してから新世代を公開し、旧世代が退役して終わるまで進める。

    転送側ごとの受信の経過と、会話の切断を受けた接続の識別子を返す。  pyfltr: allow-comment
    """
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    registry = GenerationRegistry(directory)
    registry.reserve("old", tmp_path / "old", "1.0.0")
    disconnected: list[str] = []

    async def disconnect(_self: ServiceCoordinator, identifier: str) -> None:
        disconnected.append(identifier)

    monkeypatch.setattr(ServiceCoordinator, "disconnect", disconnect)
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "old", stop=stop))
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as resident:
        try:
            async with asyncio.timeout(10):
                while not (directory / "old.json").exists():
                    assert not serving.done()
                    await asyncio.sleep(0.01)
            old = json.loads((directory / "old.json").read_text(encoding="utf-8"))
            registry.publish("old", endpoint=old["endpoint"], process=old["process"], server_instance=old["server_instance"])
            forwarding = {}
            for connection_id in connection_ids:
                connected = threading.Event()
                forwarding[connection_id] = asyncio.create_task(
                    asyncio.to_thread(_forward_until_closed, directory, caller, connection_id, connected)
                )
                async with asyncio.timeout(10):
                    while not connected.is_set():
                        assert not forwarding[connection_id].done()
                        await asyncio.sleep(0.01)
            registry.reserve("new", tmp_path / "new", "1.0.1")
            new = dict(old, generation="new", process=service_transport.process_identity(resident.pid))
            registry.write_ready(new)
            registry.publish("new", endpoint=new["endpoint"], process=new["process"])
            async with asyncio.timeout(15):
                await serving
                events = {connection_id: await task for connection_id, task in forwarding.items()}
            return events, disconnected
        finally:
            stop.set()
            await asyncio.gather(serving, return_exceptions=True)
            resident.kill()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_retiring_generation_redirects_after_transient_target_read_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退役判定の直後に切替先を一度読めなくても、次の周回で接続へ切替を通知し、ACKを受けて自ら接続を閉じて退役する。

    pyfltr: allow-comment
    """
    current, can_retire = ServiceCoordinator._current, ServiceCoordinator.can_retire
    retiring: list[bool] = []
    failures: list[str] = []

    def observed_can_retire(self: ServiceCoordinator) -> bool:
        result = can_retire(self)
        if result:
            retiring.append(True)
        return result

    def flaky(self: ServiceCoordinator) -> dict:
        if retiring and not failures:
            failures.append(self.generation)
            raise OSError("切替先を一時的に読めない")
        return current(self)

    monkeypatch.setattr(ServiceCoordinator, "can_retire", observed_can_retire)
    monkeypatch.setattr(ServiceCoordinator, "_current", flaky)
    events, disconnected = await _retire_with_forwarders(tmp_path, monkeypatch, ["forwarder"])
    assert (failures, events, disconnected) == (["old"], {"forwarder": ["redirect:new", "closed"]}, ["forwarder"])


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_retiring_generation_resends_redirect_after_transient_send_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """切替の通知を一度送れなくても、次の周回で送り直し、ACKを受けて自ら接続を閉じて退役する。  pyfltr: allow-comment"""
    redirect = service._SendStream.redirect
    failures: list[dict] = []

    async def flaky(self: service._SendStream, target: dict) -> None:
        if not failures:
            failures.append(target)
            raise OSError("切替の通知を一時的に送れない")
        await redirect(self, target)

    monkeypatch.setattr(service._SendStream, "redirect", flaky)
    events, disconnected = await _retire_with_forwarders(tmp_path, monkeypatch, ["forwarder"])
    assert (len(failures), events, disconnected) == (1, {"forwarder": ["redirect:new", "closed"]}, ["forwarder"])


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_retiring_generation_notifies_remaining_peers_when_one_closes_just_before_send(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通知の直前に終了処理へ入った接続はその回収に任せ、残りの接続へ通知を続けて退役する。  pyfltr: allow-comment"""
    redirect = service._SendStream.redirect
    closed_before_send: list[dict] = []

    async def closing(self: service._SendStream, target: dict) -> None:
        if not closed_before_send:
            closed_before_send.append(target)
            await self._peer.close()
        await redirect(self, target)

    monkeypatch.setattr(service._SendStream, "redirect", closing)
    events, disconnected = await _retire_with_forwarders(tmp_path, monkeypatch, ["first", "second"])
    assert len(closed_before_send) == 1
    assert sorted(events.values()) == [["closed"], ["redirect:new", "closed"]]
    assert sorted(disconnected) == ["first", "second"]
