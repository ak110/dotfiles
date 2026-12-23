"""Windowsの実named pipeとOSが返す接続相手の世代を検証する。"""

import os
import subprocess
import sys
import threading
import uuid
from multiprocessing import connection

import pytest

from agent_toolkit._agents_server import service_transport
from agent_toolkit._agents_server import windows_service_transport as transport

pytestmark = [pytest.mark.windows, pytest.mark.skipif(os.name != "nt", reason="実Win32 APIが必要")]


def test_pipe_connection_checks_the_expected_process() -> None:
    """古い版の管理サービスへつなぐ側が、相手のプロセスを確かめてからメッセージを往復させる。  pyfltr: allow-comment"""
    address = rf"\\.\pipe\agent-toolkit-test-{uuid.uuid4()}"
    identity = transport.process_identity(os.getpid())
    with connection.Listener(address, family="AF_PIPE") as listener:

        def serve() -> None:
            with listener.accept() as peer:
                service_transport.send(peer, {"ok": service_transport.receive(peer)["test"]})
            with listener.accept():
                pass

        reader = threading.Thread(target=serve)
        reader.start()
        with service_transport.connect(address, identity) as peer:
            service_transport.send(peer, {"test": True})
            assert service_transport.receive(peer) == {"ok": True}
        with (
            pytest.raises(FileNotFoundError, match="世代が終了しました"),
            service_transport.connect(address, f"{identity}1"),
        ):
            pytest.fail("別のプロセスへ接続した")
        reader.join(20)
        assert not reader.is_alive()


def test_listed_process_alive_matches_open_identity_of_running_process() -> None:
    identity = transport.process_identity(os.getpid())
    pid, created = identity.split(":")
    assert transport.listed_process_alive(identity)
    assert not transport.listed_process_alive(f"{pid}:{int(created) + 1}")


def test_process_alive_rejects_exited_process_with_open_handle() -> None:
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
        try:
            identity = transport.process_identity(child.pid)
            assert service_transport.process_alive(identity)
        finally:
            child.terminate()
            child.wait()
        assert not service_transport.process_alive(identity)
