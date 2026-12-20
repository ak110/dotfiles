import contextlib
import errno
import json
import os
import pathlib
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import service, service_forward, service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import (
    agents_generation_index,
    plugin_environment,
    runtime_environment,
    service_alive,
    service_distribution,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="名前空間とflockの印はPOSIXだけで使う")

# 別の名前空間で動くプロセスの識別子。この名前空間の/procには現れない。  # pyfltr: allow-comment
_OTHER = "4194303:1"


def _service_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "services" / "agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    return directory


def test_marker_reports_service_alive_only_while_held(tmp_path: pathlib.Path) -> None:
    GenerationRegistry(tmp_path).current()
    assert not service_transport.process_visible(_OTHER)
    with service_alive.hold(tmp_path, _OTHER):
        assert service_transport.process_alive(_OTHER)
        assert agents_generation_index.generation_process_alive(_OTHER)
    assert not service_transport.process_alive(_OTHER)
    assert not agents_generation_index.generation_process_alive(_OTHER)


def test_ensure_service_from_other_namespace_keeps_acceptance(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-10、別の名前空間の起動確認が常駐を終了と誤り、受付を上書きした。  pyfltr: allow-comment"""
    directory = _service_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    record: service_types.GenerationTarget = {"generation": "G1", "endpoint": "resident-endpoint", "process": _OTHER}
    launches: list[object] = []
    monkeypatch.setattr(service_forward, "_launch_service", lambda *args, **_kwargs: launches.append(args))
    with service_alive.hold(directory, _OTHER):
        registry.write_ready(record)
        registry.publish("G1", endpoint=record["endpoint"], process=_OTHER)
        before = (directory / "generations.json").read_text(encoding="utf-8")
        caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
        with pytest.raises(RuntimeError, match="別のPID・ネットワーク名前空間"):
            service_forward.ensure_service(caller, tmp_path)
        assert not launches
        assert (directory / "generations.json").read_text(encoding="utf-8") == before
        assert json.loads((directory / "G1.json").read_text(encoding="utf-8"))["process"] == _OTHER


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの通常受付の判定")
@pytest.mark.parametrize("condition", ["cold", "hidden", "net-only", "switched"])
@pytest.mark.parametrize("boundary", ["reserve", "publish"])
def test_update_cannot_reserve_or_publish_a_new_shared_candidate_without_current_peer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, condition: str, boundary: str
) -> None:
    directory = _service_directory(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    if condition != "cold":
        registry.publish("G1", endpoint="resident", process=_OTHER)
    previous = registry.current()
    monkeypatch.setattr(service_transport, "process_visible", lambda _identity: condition not in ("cold", "hidden"))
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G2", "2.0.0"))
    monkeypatch.setattr(service_distribution, "identity", lambda _root: ("root", "digest"))
    got = []

    def ping(target: dict, operation: str, _arguments: dict, **_kwargs: object) -> dict:
        assert previous is not None and target == previous and operation == "ping"
        got.append(operation)
        if condition == "net-only":
            raise ConnectionRefusedError
        registry.reserve("other", tmp_path, "3.0.0")
        registry.publish("other", endpoint="new", process="10:11")
        return {"generation": "G1"}

    monkeypatch.setattr(service_rpc, "request_sync", ping)
    caller = runtime_environment.CallerContext(
        {service_forward.DEFER_PUBLISH_ENV: "1", service_distribution.UPDATE_ENV: "1"}, tmp_path
    )
    if boundary == "reserve":
        with pytest.raises(RuntimeError, match="通常受付と通信できる名前空間を確認できない"):
            service_forward.ensure_service(caller, tmp_path)
    else:
        with pytest.raises(RuntimeError, match="候補を公開しません"):
            service_forward.publish_service(caller, tmp_path, timeout=1, approved=("root", "digest"))
    assert "G2" not in registry.generations()
    assert not (directory / "G2.json").exists()
    if condition == "switched":
        current = registry.current()
        assert current is not None and current["generation"] == "other"
    else:
        assert registry.current() == previous
    assert len(got) == (1 if condition in ("switched", "net-only") else 0)


def test_restore_does_not_mistake_other_namespace_service_for_exited(tmp_path: pathlib.Path) -> None:
    registry = GenerationRegistry(tmp_path)
    host = service_transport.process_identity(os.getpid())
    registry.reserve("old", tmp_path, "0.9.0")
    registry.publish("old", endpoint="old-endpoint", process=host)
    registry.reserve("G1", tmp_path, "1.0.0")
    with service_alive.hold(tmp_path, _OTHER):
        registry.publish("G1", endpoint="other-endpoint", process=_OTHER)
        restored = registry.restore()
    assert restored is not None and (restored["generation"], restored["process"]) == ("G1", _OTHER)


def test_listen_reports_responding_holder_of_same_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.contextmanager
    def occupied(_address: str):
        raise OSError(errno.EADDRINUSE, "Address already in use")
        yield

    monkeypatch.setattr(service_transport, "listen", occupied)
    monkeypatch.setattr(service, "_responding_generation", lambda _address: "G1")
    with pytest.raises(service_transport.AcceptanceHeld), service._listen_or_join("address", "G1"):
        pass
    monkeypatch.setattr(service, "_responding_generation", lambda _address: None)
    with pytest.raises(OSError, match="応答しない別のプロセス") as raised, service._listen_or_join("address", "G1"):
        pass
    assert "ss -xlp" in str(raised.value)


def test_ensure_service_joins_resident_after_acceptance_held_exit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ世代の受付口を常駐が持つ時、新しい起動の終了を失敗にせず、常駐が書き直した記録へつなぐ。  pyfltr: allow-comment"""
    directory = _service_directory(tmp_path, monkeypatch)
    record = {"generation": "G1", "endpoint": "G1", "process": service_transport.process_identity(os.getpid())}
    held = SimpleNamespace(
        pid=0, returncode=75, poll=lambda: service_transport.ACCEPTANCE_HELD_EXIT, wait=lambda timeout=None: 0
    )
    monkeypatch.setattr(service_forward, "_launch_service", lambda *_args, **_kwargs: held)
    monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: pathlib.Path(sys.executable))
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        (directory / "G1.json").write_text(json.dumps(record), encoding="utf-8")

    @contextlib.contextmanager
    def connect(_address: str, _expected: str):
        yield SimpleNamespace(poll=lambda _timeout: True)

    monkeypatch.setattr(service_forward.time, "sleep", sleep)
    monkeypatch.setattr(service_transport, "connect", connect)
    monkeypatch.setattr(service_transport, "send", lambda _peer, _payload: None)
    monkeypatch.setattr(service_transport, "receive", lambda _peer: {"result": {"generation": "G1"}})
    monkeypatch.setattr(service_forward.os, "killpg", lambda *_args: None)
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    assert service_forward.ensure_service(caller, tmp_path) == record
    assert sleeps


def test_ensure_service_reports_holder_that_never_reclaims(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _service_directory(tmp_path, monkeypatch)
    held = SimpleNamespace(
        pid=0, returncode=75, poll=lambda: service_transport.ACCEPTANCE_HELD_EXIT, wait=lambda timeout=None: 0
    )
    monkeypatch.setattr(service_forward, "_launch_service", lambda *_args, **_kwargs: held)
    monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: pathlib.Path(sys.executable))
    clock = [0.0]

    def sleep(_seconds: float) -> None:
        clock[0] += 31.0

    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=lambda: 0.0))
    monkeypatch.setattr(service_forward.os, "killpg", lambda *_args: None)
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    with pytest.raises(TimeoutError, match="受付を取り戻しませんでした") as raised:
        service_forward.ensure_service(caller, tmp_path)
    assert "常駐を終了してから再接続する" in str(raised.value)
