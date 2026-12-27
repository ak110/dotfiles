import asyncio
import collections
import concurrent.futures
import pathlib
import subprocess
import threading
import time
import typing
from types import SimpleNamespace

import pytest
import quart

from agent_toolkit._atk.ssh import ssh_mux, ssh_transport
from agent_toolkit._common import process_tree


class _Process:
    exit_code: int | None = None

    def poll(self) -> int | None:
        return self.exit_code


def test_transport_reuses_live_peer_and_separates_new_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[tuple[list[str], _Process]] = []
    stopped: list[_Process] = []

    def spawn(argv, **_kwargs):
        process = _Process()
        launched.append((argv, process))
        return process

    monkeypatch.setattr(ssh_transport, "_can_own_control", lambda *_args: True)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(pathlib.Path, "is_socket", lambda _path: True)
    monkeypatch.setattr(ssh_transport, "stop_process_tree", stopped.append)
    transport = ssh_transport._Transport(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: transport.path("first", 10), range(4)))
    assert len(set(paths)) == len(launched) == 1
    first = paths[0]
    second = transport.path("second", 10)
    assert second != first
    launched[0][1].exit_code = 255
    new = transport.path("first", 10)
    assert new not in (first, second)
    assert launched[0][0][-1] == launched[2][0][-1] == "first"
    assert launched[1][0][-1] == "second"
    assert "ProxyCommand=false" not in launched[2][0]
    assert "ProxyCommand=false" in ssh_transport.client_options(first)
    transport.close()
    assert collections.Counter(stopped) == collections.Counter([launched[1][1], launched[2][1]])
    assert second is not None and not pathlib.Path(second).parent.exists()
    with pytest.raises(OSError, match="受付を終了"):
        transport.path("first", 10)


def test_slow_peer_does_not_hold_up_a_different_peer(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stalled = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(ssh_transport, "_can_own_control", lambda *_args: True)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: _Process())
    monkeypatch.setattr(ssh_transport, "stop_process_tree", lambda _process: None)

    def wait_for_socket(_path, _process, command, _deadline):
        if command[-1] == "slow":
            stalled.set()
            assert release.wait()

    monkeypatch.setattr(ssh_transport, "_wait_for_socket", wait_for_socket)
    transport = ssh_transport._Transport(tmp_path)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(transport.path, "slow", 10)
            try:
                assert stalled.wait()
                fast = transport.path("fast", 10)
                assert not pending.done()
            finally:
                release.set()
            assert pending.result() != fast
    finally:
        transport.close()


@pytest.mark.asyncio
async def test_windows_client_registers_the_multiplexed_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_transport, "os", SimpleNamespace(name="nt"))
    app = quart.Quart(__name__)
    ssh_transport.install(app)

    async with app.app_context():
        assert ssh_transport.enabled()
        assert isinstance(app.extensions[ssh_transport._APP_KEY], ssh_mux.MuxTransport)
        assert ssh_transport.client_options(None) == ()
    await asyncio.to_thread(ssh_transport.close, app)


def test_transport_uses_client_configuration_when_control_options_are_explicit(tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_transport, "_can_own_control", lambda *_args: False)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("ユーザーの設定で接続を共有する"))
    transport = ssh_transport._Transport(tmp_path)
    try:
        assert transport.path("peer", 10) is None
    finally:
        transport.close()


@pytest.mark.asyncio
async def test_transport_expires_idle_master_after_resident_process_exits(tmp_path, monkeypatch):
    connected = asyncio.Event()
    child = asyncio.create_task(connected.wait())
    expired = threading.Event()

    async def wait_for_exit() -> int:
        await child
        return 0

    monkeypatch.setattr(ssh_transport, "_can_own_control", lambda *_args: True)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: _Process())
    monkeypatch.setattr(pathlib.Path, "is_socket", lambda _path: True)
    monkeypatch.setattr(ssh_transport, "stop_process_tree", lambda _process: expired.set())
    transport = ssh_transport._Transport(tmp_path)
    try:
        socket = transport.path("peer", 10)
        assert socket is not None
        transport.track_resident(socket, wait_for_exit)
        monkeypatch.setattr(ssh_transport, "_IDLE_TIMEOUT", 0.06)
        peer = transport._peers["peer"]
        assert peer.timer is not None
        peer.timer.cancel()
        transport._schedule(peer, 0.06)
        assert not await asyncio.to_thread(expired.wait, 0.15)
        connected.set()
        await child
        await asyncio.to_thread(expired.wait)
    finally:
        connected.set()
        await child
        transport.close()


def test_socket_wait_stops_when_the_owner_cancels(tmp_path: pathlib.Path) -> None:
    cancelled = threading.Event()
    cancelled.set()
    started = time.monotonic()
    with process_tree.cancel_scope(cancelled), pytest.raises(process_tree.ProcessCancelled):
        ssh_transport._wait_for_socket(
            tmp_path / "socket", typing.cast(subprocess.Popen[bytes], _Process()), ["ssh"], started + 60
        )
