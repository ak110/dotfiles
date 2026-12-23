import json
import os
import pathlib

import pytest

from agent_toolkit._agents_server import service_owner_lookup, service_transport, service_types


def _target(directory: pathlib.Path, instance: str) -> service_types.ReadyTarget:
    return {
        "server_instance": instance,
        "generation": "the-same-generation",
        "endpoint": service_transport.endpoint(directory, "the-same-generation"),
        "process": "125:37",
        "epoch": 2,
        "root": str(directory),
    }


def _record(directory: pathlib.Path, target: service_types.ReadyTarget, alternate: pathlib.Path | None = None) -> None:
    """古い版の管理サービスが残す、所有者の記録を書く。  pyfltr: allow-comment"""
    path = service_owner_lookup._record_path(directory, target["server_instance"])
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({**target, "owner_endpoint": None if alternate is None else str(alternate)}), encoding="utf-8")


def test_owner_lookup_reads_the_record_of_each_instance(tmp_path: pathlib.Path) -> None:
    previous = _target(tmp_path, "previous-instance")
    current = _target(tmp_path, "current-instance")
    alternate = service_owner_lookup.socket_path(tmp_path, previous["server_instance"])
    _record(tmp_path, current)
    _record(tmp_path, previous, alternate)
    assert service_owner_lookup.lookup(tmp_path, "missing") is None
    assert service_owner_lookup.lookup(tmp_path, previous["server_instance"]) == {
        **previous,
        "owner_endpoint": None if alternate is None else str(alternate),
    }
    assert service_owner_lookup.lookup(tmp_path, current["server_instance"]) == {**current, "owner_endpoint": None}


def test_owner_lookup_rejects_an_endpoint_outside_the_scope(tmp_path: pathlib.Path) -> None:
    other = tmp_path / "unrelated"
    target = _target(other, "instance")
    _record(tmp_path, target)
    assert service_owner_lookup.lookup(tmp_path, target["server_instance"]) is None


def test_owner_socket_path_can_be_unavailable_without_losing_resolution(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / ("x" * 108)
    directory.mkdir()
    target = _target(directory, "instance")
    assert service_owner_lookup.socket_path(directory, target["server_instance"]) is None
    _record(directory, target)
    owner = service_owner_lookup.lookup(directory, target["server_instance"])
    assert owner == {**target, "owner_endpoint": None}
    if os.name == "nt":
        assert owner["endpoint"].startswith("\\\\.\\pipe\\")


@pytest.mark.parametrize(
    ("observed", "ended"), [("125:37", False), ("125:38", True), (FileNotFoundError(), True), (PermissionError(), False)]
)
def test_process_ended_requires_positive_evidence(monkeypatch, observed, ended):
    def read(pid):
        assert pid == 125
        if isinstance(observed, OSError):
            raise observed
        return observed

    monkeypatch.setattr(service_transport, "process_identity", read)
    assert service_owner_lookup.process_ended("125:37") is ended
