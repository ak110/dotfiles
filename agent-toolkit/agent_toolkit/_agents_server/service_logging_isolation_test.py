from __future__ import annotations

import asyncio
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import uuid
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

import pytest

from agent_toolkit._agents_server import service_transport, service_wire
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import mcp_environment, runtime_environment, storage_locations

_MARKER = "synthetic list failure"
_SENTINEL = b"fake default log\n"


def _request(directory: pathlib.Path, generation: str, process: subprocess.Popen[bytes], env: dict[str, str]) -> None:
    address = service_transport.endpoint(directory, generation)
    deadline = time.monotonic() + 12
    ready = directory / f"{generation}.json"
    while not ready.is_file():
        assert process.poll() is None, "synthetic service exited before readiness"
        assert time.monotonic() < deadline, "synthetic service did not become ready"
        time.sleep(0.02)

    def receive(peer: Any) -> dict:
        assert peer.poll(5), "synthetic service did not answer"
        return service_transport.receive(peer)

    target = json.loads(ready.read_bytes())
    assert target["generation"] == generation and target["endpoint"] == address
    with service_transport.connect(address, target["process"]) as peer:
        service_transport.send(peer, service_wire.hello(env, str(directory), uuid.uuid4().hex, None))
        assert receive(peer) == service_wire.READY
        service_transport.send(
            peer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
            },
        )
        assert receive(peer)["id"] == 1
        service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        service_transport.send(
            peer, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list", "arguments": {}}}
        )
        result = receive(peer)
        assert result["id"] == 2 and result["result"]["isError"]
        assert _MARKER in result["result"]["content"][0]["text"]


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの実named pipeが必要")
@pytest.mark.parametrize("isolated", [True, False])
def test_service_log_follows_namespace(tmp_path: pathlib.Path, isolated: bool) -> None:
    default = tmp_path / "default"
    default.mkdir()
    fake_log = default / "agent-toolkit" / "agents-server.log"
    fake_log.parent.mkdir()
    fake_log.write_bytes(_SENTINEL)
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR") if name in os.environ}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"), str(default)))
    env.update({"PATH": str(default), "AGENT_TOOLKIT_TEST_ISOLATION": "1", "PYTHONIOENCODING": "utf-8"})
    if isolated:
        env[storage_locations.STORAGE_ROOT_ENV] = str(tmp_path / "isolated")
    caller = runtime_environment.CallerContext(env, tmp_path)
    directory = service_transport.namespace(caller)
    generation = uuid.uuid4().hex
    GenerationRegistry(directory).reserve(generation, pathlib.Path(__file__).resolve().parents[2], "1.0.0")
    service_env = mcp_environment.shared_service_environment(env, retained=())
    assert storage_locations.STORAGE_ROOT_ENV not in service_env
    service_env[storage_locations.TEST_ISOLATION_ENV] = "1"

    with (
        (tmp_path / "worker.log").open("wb") as diagnostics,
        subprocess.Popen(
            [sys.executable, "-I", __file__, str(directory), generation, str(tmp_path)],
            cwd=tmp_path,
            env=service_env,
            stdout=diagnostics,
            stderr=subprocess.STDOUT,
        ) as worker,
    ):
        try:
            _request(directory, generation, worker, env)
        finally:
            (tmp_path / "stop").touch()
            try:
                worker.wait(timeout=7)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
    assert worker.returncode == 0, (tmp_path / "worker.log").read_text(encoding="utf-8", errors="replace")
    observed = directory.parent.parent / fake_log.name
    if isolated:
        assert fake_log.read_bytes() == _SENTINEL
    assert _MARKER in observed.read_text(encoding="utf-8")


def _worker() -> int:
    directory, generation, prefix = sys.argv[1:]
    workspace = pathlib.Path(prefix).resolve()
    if not pathlib.Path(directory).resolve().is_relative_to(workspace):
        raise AssertionError("synthetic service namespace must be inside workspace")

    self_pipe = False
    read_roots = (
        workspace,
        pathlib.Path(__file__).resolve().parents[2],
        pathlib.Path(sys.base_prefix).resolve(),
        pathlib.Path(sys.prefix).resolve(),
    )

    def guard(event: str, args: tuple[Any, ...]) -> None:
        if event in {"socket.connect", "socket.bind"}:
            if not self_pipe or args[1][0] != "127.0.0.1":
                raise AssertionError(f"unexpected socket endpoint: {event}")
        elif event in {"subprocess.Popen", "os.system", "os.spawn", "os.exec", "socket.getaddrinfo"}:
            raise AssertionError(f"unexpected external I/O: {event}")
        if (
            event == "open"
            and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
            or event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod"}
        ):
            verify_path(args[0])
        elif event == "open" and not isinstance(args[0], int):
            target = pathlib.Path(os.fsdecode(args[0])).resolve()
            if not any(target.is_relative_to(root) for root in read_roots):
                raise AssertionError(f"synthetic worker cannot read outside known trial inputs: {target.name}")
        elif event == "os.rename":
            verify_path(args[0])
            verify_path(args[1])

    def verify_path(path: Any) -> None:
        if not isinstance(path, int) and not pathlib.Path(os.fsdecode(path)).resolve().is_relative_to(workspace):
            raise AssertionError("synthetic worker cannot write outside its workspace")

    sys.addaudithook(guard)
    sys.dont_write_bytecode = True
    from agent_toolkit._agents_server import logging_config, service

    async def monitor(_self: Any) -> None:
        await asyncio.Future()

    async def fail_read_only(_self: Any, _context: Any, params: Any) -> None:
        assert params.name == "list"
        raise RuntimeError(_MARKER)

    real_run = service.run
    listen = service_transport.listen
    address = service_transport.endpoint(pathlib.Path(directory), generation)

    def local_listener(endpoint: str) -> Any:
        assert endpoint == address
        return listen(endpoint)

    def unexpected_connect(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("synthetic service must not connect to another service")

    socketpair = socket.socketpair

    def event_loop_pipe() -> tuple[socket.socket, socket.socket]:
        nonlocal self_pipe
        self_pipe = True
        try:
            return socketpair()
        finally:
            self_pipe = False

    async def supervised(*args: Any, **kwargs: Any) -> None:
        stop = asyncio.Event()

        async def watch() -> None:
            for _ in range(400):
                if (workspace / "stop").is_file():
                    break
                await asyncio.sleep(0.05)
            stop.set()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(watch())
            await real_run(*args, stop=stop, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "socketpair", event_loop_pipe)
        patch.setattr(service_transport, "listen", local_listener)
        patch.setattr(service_transport, "connect", unexpected_connect)
        patch.setattr(service, "_process_name", lambda _pid: "synthetic")
        patch.setattr(service.load_breakdown, "_thread_read", lambda: None)
        patch.setattr(service.plugin_root, "retain_existing_copies", lambda: None)
        patch.setattr(service.host_observation, "observe_host", lambda _pid: (None, None))
        patch.setattr(service.ServiceManagers, "_monitor", monitor)
        patch.setattr(service.ServiceCoordinator, "call_tool", fail_read_only)
        patch.setattr(service, "run", supervised)
        sys.argv[:] = [__file__, directory, generation]
        try:
            return service.main()
        finally:
            logging_config.close_logging()


if __name__ == "__main__":
    raise SystemExit(_worker())
