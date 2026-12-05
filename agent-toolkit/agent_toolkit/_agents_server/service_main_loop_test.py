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


def _forward_until_redirect(
    directory: pathlib.Path, caller: runtime_environment.CallerContext, connected: threading.Event
) -> list[str]:
    ready = json.loads((directory / "old.json").read_text(encoding="utf-8"))
    redirected: list[str] = []
    with service_transport.connect(ready["endpoint"], ready["process"]) as peer:
        service_transport.send(
            peer,
            {
                "environment": dict(caller.environment),
                "cwd": str(caller.cwd),
                "connection_id": "forwarder",
                "parent_settings": caller.parent_settings,
                "forwarder_protocol": 1,
            },
        )
        assert peer.poll(10) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
        connected.set()
        while peer.poll(10):
            packet = service_transport.receive(peer)
            if packet.get("kind") == "redirect":
                redirected.append(packet["target"]["generation"])
                service_transport.send(peer, {"kind": "redirect_ack"})
                break
    return redirected


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_retiring_generation_redirects_after_transient_target_read_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退役判定の直後に切替先を一度読めなくても、次の周回で接続へ切替を通知し、ACKを受けて退役する。  pyfltr: allow-comment"""
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_transport.namespace(caller)
    registry = GenerationRegistry(directory)
    registry.reserve("old", tmp_path / "old", "1.0.0")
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
    disconnected: list[str] = []

    async def disconnect(_self: ServiceCoordinator, identifier: str) -> None:
        disconnected.append(identifier)

    monkeypatch.setattr(ServiceCoordinator, "disconnect", disconnect)
    stop, connected = asyncio.Event(), threading.Event()
    serving = asyncio.create_task(service.run(directory, "old", stop=stop))
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as resident:
        try:
            async with asyncio.timeout(10):
                while not (directory / "old.json").exists():
                    assert not serving.done()
                    await asyncio.sleep(0.01)
            old = json.loads((directory / "old.json").read_text(encoding="utf-8"))
            registry.publish("old", endpoint=old["endpoint"], process=old["process"], server_instance=old["server_instance"])
            forwarding = asyncio.create_task(asyncio.to_thread(_forward_until_redirect, directory, caller, connected))
            async with asyncio.timeout(10):
                while not connected.is_set():
                    assert not forwarding.done()
                    await asyncio.sleep(0.01)
            registry.reserve("new", tmp_path / "new", "1.0.1")
            new = dict(old, generation="new", process=service_transport.process_identity(resident.pid))
            registry.write_ready(new)
            registry.publish("new", endpoint=new["endpoint"], process=new["process"])
            async with asyncio.timeout(15):
                redirected = await forwarding
                await serving
            assert (failures, redirected, disconnected) == (["old"], ["new"], ["forwarder"])
        finally:
            stop.set()
            await asyncio.gather(serving, return_exceptions=True)
            resident.kill()
