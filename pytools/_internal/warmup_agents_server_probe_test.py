import contextlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import types
from multiprocessing import connection

import pytest
from agent_toolkit._agents_server import service_transport, service_wire
from agent_toolkit._common import process_tree

from pytools._internal import warmup_agents_server as _warmup


@pytest.mark.parametrize(
    ("spawned", "finished", "accepted"), [(11.0, 17.0, True), (11.0, 19.0, False), (11.0, 20.0, False), (14.0, 17.0, False)]
)
def test_probe_counts_spawn_and_rejects_success_at_or_after_the_cutoff(tmp_path, monkeypatch, spawned, finished, accepted):
    now = iter((10.0, spawned, finished))
    monkeypatch.setattr(_warmup, "time", types.SimpleNamespace(monotonic=lambda: next(now)))
    target = {"generation": "fixture", "process": "fixture-process", "endpoint": str(tmp_path / "fixture")}

    communicated = []
    closed = []

    def communicate(payload, *, timeout):
        assert json.loads(payload) == target and timeout == 19.0 - process_tree.RECLAIM_TIMEOUT_SECONDS - spawned
        communicated.append(payload)

    @contextlib.contextmanager
    def run(command, *, stdin, **kwargs):
        assert str(tmp_path) not in " ".join(command) and stdin == subprocess.PIPE
        try:
            yield types.SimpleNamespace(communicate=communicate, returncode=0)
        finally:
            closed.append(True)

    monkeypatch.setattr(process_tree, "process_scope", run)
    assert _warmup._probe_current_acceptance(target, 19.0) is accepted
    assert closed == [True] and bool(communicated) is (spawned < 14.0)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの認証付き名前付きパイプを使う")
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "case", ["healthy", "wrong-generation", "held-response", "busy-connect", "partial-json", "wrong-identity"]
)
def test_native_probe_wait_is_bounded_and_reaps_its_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    endpoint = service_transport.endpoint(tmp_path, "fixture")
    target = {"generation": "fixture", "process": service_transport.process_identity(os.getpid()), "endpoint": endpoint}
    if case == "wrong-identity":
        target["process"] = f"{os.getpid()}:0"
    released = threading.Event()
    received = []
    children = []
    scope = process_tree.process_scope

    @contextlib.contextmanager
    def observe(*args, **kwargs):
        with scope(*args, **kwargs) as child:
            children.append(service_transport.process_identity(child.pid))
            yield child

    monkeypatch.setattr(process_tree, "process_scope", observe)

    def reply(listener):
        while not released.is_set():
            try:
                peer = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if released.is_set():
                    return
                raise
            with peer:
                service_transport.authenticate(peer, server=True)
                if case == "wrong-identity":
                    with pytest.raises((EOFError, OSError)):
                        service_transport.receive(peer)
                    return
                received.append(service_transport.receive(peer))
                if case == "held-response":
                    released.wait()
                elif case == "partial-json":
                    peer.send_bytes(b'{"result":{"generation":')
                else:
                    generation = "wrong" if case == "wrong-generation" else "fixture"
                    service_transport.send(peer, {"result": {"generation": generation}})
                return

    with contextlib.ExitStack() as stack:
        if case == "busy-connect":
            stack.enter_context(connection.Listener(endpoint, family="AF_PIPE", authkey=None))
            stack.enter_context(connection.Client(endpoint, family="AF_PIPE", authkey=None))
        else:
            listener = stack.enter_context(service_transport.listen(endpoint))
            reader = threading.Thread(target=reply, args=(listener,))
            reader.start()
            stack.callback(reader.join)
            stack.callback(listener.close)
            stack.callback(released.set)
        cutoff = time.monotonic() + process_tree.RECLAIM_TIMEOUT_SECONDS + 2
        assert _warmup._probe_current_acceptance(target, cutoff) is (case == "healthy")
        assert time.monotonic() < cutoff
        assert len(children) == 1 and not service_transport.process_alive(children[0])
    assert received == ([] if case in {"busy-connect", "wrong-identity"} else [service_wire.rpc_request("ping", {})])
